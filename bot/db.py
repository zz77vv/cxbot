"""轻量异步 SQLite 存储层（核心状态/缓存/健康表，WAL 模式，含平滑迁移）。"""
from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

BEIJING_TZ = timezone(timedelta(hours=8))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    phone TEXT PRIMARY KEY,
    flood_until REAL NOT NULL DEFAULT 0,
    jr_cooldown_until REAL NOT NULL DEFAULT 0,
    jr_membership TEXT NOT NULL DEFAULT 'unknown' CHECK(jr_membership IN ('unknown', 'free', 'member')),
    jr_membership_checked_at REAL NOT NULL DEFAULT 0,
    jr_membership_epoch INTEGER NOT NULL DEFAULT 0,
    jr_preverify_date TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS checkins (
    phone TEXT NOT NULL,
    bot_key TEXT NOT NULL,
    last_attempt_at REAL NOT NULL DEFAULT 0,
    last_success_at REAL NOT NULL DEFAULT 0,
    next_at REAL NOT NULL DEFAULT 0,
    last_status TEXT NOT NULL DEFAULT 'unknown',
    PRIMARY KEY (phone, bot_key)
);

CREATE TABLE IF NOT EXISTS jr_usage (
    phone TEXT NOT NULL,
    usage_date TEXT NOT NULL,
    used_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (phone, usage_date)
);

CREATE TABLE IF NOT EXISTS result_cache (
    cache_key TEXT PRIMARY KEY,
    result_type TEXT NOT NULL CHECK(result_type IN ('text', 'file')),
    result_text TEXT NOT NULL DEFAULT '',
    file_path TEXT,
    file_name TEXT,
    expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_result_cache_expires ON result_cache(expires_at);

CREATE TABLE IF NOT EXISTS health_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0
);
"""


def beijing_date(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, BEIJING_TZ).date().isoformat()


def make_cache_key(prefix: str, text: str) -> str:
    normalized = re.sub(r"\s+", " ", (text or "").strip()).casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"


@dataclass(frozen=True)
class CachedResult:
    result_type: str  # 'text' | 'file'
    text: str = ""
    file_path: str | None = None
    file_name: str | None = None


def _cleanup_cache_files_sync(
    cache_dir: Path,
    candidates: dict[Path, float] | set[Path],
    active: set[Path],
    orphan_grace_seconds: float = 3600.0,
) -> int:
    if not cache_dir.is_dir():
        return 0
    deleted = 0
    base = cache_dir.resolve()
    now = time.time()
    explicit: dict[Path, float] = {}
    candidate_items = candidates.items() if isinstance(candidates, dict) else ((p, 0.0) for p in candidates)
    for candidate, expires_at in candidate_items:
        try:
            if candidate.is_symlink():
                continue
            resolved = candidate.resolve()
            if resolved.is_relative_to(base) and resolved.is_file():
                explicit[resolved] = max(float(expires_at), explicit.get(resolved, 0.0))
        except OSError:
            continue
    try:
        scanned = {
            path.resolve()
            for path in base.rglob("*")
            if path.is_file() and not path.is_symlink()
        }
    except OSError:
        scanned = set()
    removed_parents: set[Path] = set()
    for resolved in set(explicit) | scanned:
        if resolved in active or not resolved.is_relative_to(base):
            continue
        try:
            if resolved.is_symlink() or not resolved.is_file():
                continue
            # 过期缓存文件按 expires_at 保留宽限期：请求可能刚在到期前读到路径，
            # 正要在发送前打开文件；不能仅因数据库行被删就立即 unlink。
            # 无主文件（部分结果、TTL=0、取消、换键覆盖）按 mtime 保留同样的宽限期。
            grace = max(0.0, orphan_grace_seconds)
            if resolved in explicit:
                if now - explicit[resolved] <= grace:
                    continue
            elif now - resolved.stat().st_mtime <= grace:
                continue
            resolved.unlink()
            deleted += 1
            removed_parents.add(resolved.parent)
        except OSError:
            pass
    # 只尝试删除已清理文件所在目录，绝不触碰无关/未知文件。
    for parent in sorted(removed_parents, key=lambda p: len(p.parts), reverse=True):
        while parent == base or base in parent.parents:
            if parent == base:
                break
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return deleted


class Database:
    """单连接 + 互斥事务锁的轻量级 SQLite 封装。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> Database:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        await self.conn.execute("PRAGMA busy_timeout=10000")
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA synchronous=NORMAL")
        await self.conn.executescript(SCHEMA_SQL)
        # 兼容平滑补列（已有 v3 库自动补 jr_membership_checked_at）
        async with self.conn.execute("PRAGMA table_info(accounts)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "jr_membership_checked_at" not in cols:
            await self.conn.execute(
                "ALTER TABLE accounts ADD COLUMN jr_membership_checked_at REAL NOT NULL DEFAULT 0"
            )
        if "jr_preverify_date" not in cols:
            await self.conn.execute(
                "ALTER TABLE accounts ADD COLUMN jr_preverify_date TEXT NOT NULL DEFAULT ''"
            )
        if "jr_membership_epoch" not in cols:
            await self.conn.execute(
                "ALTER TABLE accounts ADD COLUMN jr_membership_epoch INTEGER NOT NULL DEFAULT 0"
            )
        return self

    async def close(self) -> None:
        async with self._lock:
            if self.conn is not None:
                await self.conn.close()
                self.conn = None

    @asynccontextmanager
    async def tx(self):
        async with self._lock:
            assert self.conn is not None, "Database not opened"
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def fetchone(self, sql: str, params=()):
        async with self._lock:
            assert self.conn is not None, "Database not opened"
            async with self.conn.execute(sql, params) as cur:
                return await cur.fetchone()

    async def fetchall(self, sql: str, params=()):
        async with self._lock:
            assert self.conn is not None, "Database not opened"
            async with self.conn.execute(sql, params) as cur:
                return await cur.fetchall()

    async def ping(self, *, write: bool = False) -> None:
        """健康检查：至少完成一次读；write=True 时额外写一行心跳并提交。"""
        async with self._lock:
            assert self.conn is not None, "Database not opened"
            async with self.conn.execute("SELECT 1") as cur:
                await cur.fetchone()
            if not write:
                return
            now = time.time()
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    "INSERT INTO health_state(key, value, updated_at) VALUES('bot_check', 'ok', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (now,),
                )
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    # ---------- 账号状态与 JR 会员/冷却 ----------

    async def get_account_meta(self, phone: str) -> dict:
        row = await self.fetchone("SELECT * FROM accounts WHERE phone=?", (phone,))
        if not row:
            return {
                "phone": phone,
                "flood_until": 0.0,
                "jr_cooldown_until": 0.0,
                "jr_membership": "unknown",
                "jr_membership_checked_at": 0.0,
                "jr_membership_epoch": 0,
                "jr_preverify_date": "",
            }
        return dict(row)

    async def all_account_meta(self) -> dict[str, dict]:
        rows = await self.fetchall("SELECT * FROM accounts")
        return {r["phone"]: dict(r) for r in rows}

    async def set_flood_wait(self, phone: str, until_at: float) -> None:
        now = time.time()
        async with self.tx() as c:
            await c.execute(
                """
                INSERT INTO accounts(phone, flood_until, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    flood_until = MAX(flood_until, excluded.flood_until),
                    updated_at = excluded.updated_at
                """,
                (phone, until_at, now),
            )

    async def set_jr_cooldown(self, phone: str, until_at: float, *, force_free: bool = False) -> None:
        now = time.time()
        async with self.tx() as c:
            if force_free:
                await c.execute(
                    """
                    INSERT INTO accounts(phone, jr_cooldown_until, jr_membership, jr_membership_checked_at, updated_at)
                    VALUES(?, ?, 'free', ?, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        jr_cooldown_until = MAX(jr_cooldown_until, excluded.jr_cooldown_until),
                        jr_membership_checked_at = CASE
                            WHEN jr_membership='member' THEN jr_membership_checked_at
                            ELSE excluded.jr_membership_checked_at END,
                        jr_membership = CASE
                            WHEN jr_membership='member' THEN 'member'
                            ELSE 'free' END,
                        updated_at = excluded.updated_at
                    """,
                    (phone, until_at, now, now),
                )
            else:
                await c.execute(
                    """
                    INSERT INTO accounts(phone, jr_cooldown_until, updated_at) VALUES(?, ?, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        jr_cooldown_until = MAX(jr_cooldown_until, excluded.jr_cooldown_until),
                        updated_at = excluded.updated_at
                    """,
                    (phone, until_at, now),
                )

    async def set_jr_membership(
        self, phone: str, status: str, *, expected_epoch: int | None = None
    ) -> bool:
        """写入会员标记。

        expected_epoch 不为空时使用乐观并发控制：只有账号会员代际仍等于该值才写入，
        避免 /jrmem reset 之后，重置前已在途的旧查询把 member 写回来。
        """
        assert status in ("unknown", "free", "member")
        now = time.time()
        async with self.tx() as c:
            if expected_epoch is None:
                await c.execute(
                    """
                    INSERT INTO accounts(
                        phone, jr_membership, jr_membership_checked_at, jr_cooldown_until, updated_at
                    )
                    VALUES(?, ?, ?, 0.0, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        jr_membership = excluded.jr_membership,
                        jr_membership_checked_at = excluded.jr_membership_checked_at,
                        jr_cooldown_until = CASE WHEN excluded.jr_membership='member' THEN 0 ELSE jr_cooldown_until END,
                        updated_at = excluded.updated_at
                    """,
                    (phone, status, now, now),
                )
                return True

            cur = await c.execute(
                """
                UPDATE accounts SET
                    jr_membership=?,
                    jr_membership_checked_at=?,
                    jr_cooldown_until=CASE WHEN ?='member' THEN 0 ELSE jr_cooldown_until END,
                    updated_at=?
                WHERE phone=? AND jr_membership_epoch=?
                """,
                (status, now, status, now, phone, int(expected_epoch)),
            )
            if cur.rowcount:
                return True
            # 从未落库的新账号首次判定时可插入；已有账号代际不匹配则绝不覆盖。
            if int(expected_epoch) != 0:
                return False
            async with c.execute("SELECT 1 FROM accounts WHERE phone=?", (phone,)) as exists_cur:
                if await exists_cur.fetchone() is not None:
                    return False
            await c.execute(
                """
                INSERT INTO accounts(
                    phone, jr_membership, jr_membership_checked_at, jr_cooldown_until,
                    updated_at, jr_membership_epoch
                )
                VALUES(?, ?, ?, 0.0, ?, 0)
                """,
                (phone, status, now, now),
            )
            return True

    async def reset_jr_membership(self, phones: list[str] | None = None) -> int:
        """重置会员标记并递增代际，保留冷却/今日额度/预验日期；在途旧查询不得回写。"""
        now = time.time()
        async with self.tx() as c:
            if phones is None:
                cur = await c.execute(
                    "UPDATE accounts SET jr_membership='unknown', jr_membership_checked_at=0, "
                    "jr_membership_epoch=jr_membership_epoch+1, updated_at=?",
                    (now,),
                )
            elif not phones:
                return 0
            else:
                marks = ",".join("?" for _ in phones)
                cur = await c.execute(
                    f"UPDATE accounts SET jr_membership='unknown', jr_membership_checked_at=0, "
                    f"jr_membership_epoch=jr_membership_epoch+1, updated_at=? "
                    f"WHERE phone IN ({marks})",
                    (now, *phones),
                )
            return cur.rowcount

    async def set_jr_preverify_date(self, phone: str, day: str | None = None) -> None:
        target_day = day or beijing_date()
        now = time.time()
        async with self.tx() as c:
            await c.execute(
                """
                INSERT INTO accounts(phone, jr_preverify_date, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    jr_preverify_date = excluded.jr_preverify_date,
                    updated_at = excluded.updated_at
                """,
                (phone, target_day, now),
            )

    # ---------- JR 每日用量 ----------

    async def all_jr_daily_usage(self, day: str | None = None) -> dict[str, int]:
        day = day or beijing_date()
        rows = await self.fetchall(
            "SELECT phone, used_count FROM jr_usage WHERE usage_date=?", (day,)
        )
        return {row["phone"]: int(row["used_count"]) for row in rows}

    async def inc_jr_daily_usage(self, phone: str, day: str | None = None) -> int:
        day = day or beijing_date()
        async with self.tx() as c:
            await c.execute(
                """
                INSERT INTO jr_usage(phone, usage_date, used_count) VALUES(?, ?, 1)
                ON CONFLICT(phone, usage_date) DO UPDATE SET used_count = used_count + 1
                """,
                (phone, day),
            )
            async with c.execute(
                "SELECT used_count FROM jr_usage WHERE phone=? AND usage_date=?", (phone, day)
            ) as cur:
                row = await cur.fetchone()
                return int(row["used_count"])

    async def claim_jr_daily_usage(self, phone: str, limit: int, day: str | None = None) -> int | None:
        """在单个写事务内检查并占用一次免费日额度；满额返回 None。"""
        day = day or beijing_date()
        async with self.tx() as c:
            async with c.execute(
                "SELECT used_count FROM jr_usage WHERE phone=? AND usage_date=?", (phone, day)
            ) as cur:
                row = await cur.fetchone()
                used = int(row["used_count"]) if row else 0
            if used >= limit:
                return None
            await c.execute(
                """
                INSERT INTO jr_usage(phone, usage_date, used_count) VALUES(?, ?, 1)
                ON CONFLICT(phone, usage_date) DO UPDATE SET used_count = used_count + 1
                """,
                (phone, day),
            )
            return used + 1

    async def release_jr_daily_usage(
        self,
        phone: str,
        day: str | None = None,
        *,
        cooldown_token: float | None = None,
        restore_cooldown: float | None = None,
    ) -> bool:
        """退还一次尚未派发上游请求的免费日额度；可选恢复本次预写的冷却值。"""
        day = day or beijing_date()
        now = time.time()
        async with self.tx() as c:
            cur = await c.execute(
                "UPDATE jr_usage SET used_count = used_count - 1 "
                "WHERE phone=? AND usage_date=? AND used_count > 0",
                (phone, day),
            )
            if not cur.rowcount:
                return False
            await c.execute(
                "DELETE FROM jr_usage WHERE phone=? AND usage_date=? AND used_count <= 0",
                (phone, day),
            )
            if cooldown_token is not None:
                await c.execute(
                    "UPDATE accounts SET jr_cooldown_until=?, updated_at=? "
                    "WHERE phone=? AND jr_cooldown_until=?",
                    (float(restore_cooldown or 0.0), now, phone, float(cooldown_token)),
                )
            return True

    # ---------- 签到状态 ----------

    async def get_checkin(self, phone: str, bot_key: str) -> dict | None:
        row = await self.fetchone(
            "SELECT * FROM checkins WHERE phone=? AND bot_key=?", (phone, bot_key)
        )
        return dict(row) if row else None

    async def all_checkins(self) -> list[dict]:
        rows = await self.fetchall("SELECT * FROM checkins WHERE last_attempt_at > 0")
        return [dict(r) for r in rows]

    async def init_checkin(self, phone: str, bot_key: str, next_at: float) -> dict:
        async with self.tx() as c:
            await c.execute(
                "INSERT OR IGNORE INTO checkins(phone, bot_key, next_at) VALUES(?, ?, ?)",
                (phone, bot_key, next_at),
            )
            async with c.execute(
                "SELECT * FROM checkins WHERE phone=? AND bot_key=?", (phone, bot_key)
            ) as cur:
                return dict(await cur.fetchone())

    async def record_checkin(
        self, phone: str, bot_key: str, *, now: float, next_at: float, status: str, success: bool
    ) -> None:
        async with self.tx() as c:
            await c.execute(
                """
                INSERT INTO checkins(phone, bot_key, last_attempt_at, last_success_at, next_at, last_status)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(phone, bot_key) DO UPDATE SET
                    last_attempt_at = excluded.last_attempt_at,
                    last_success_at = CASE WHEN ? THEN excluded.last_success_at ELSE last_success_at END,
                    next_at = excluded.next_at,
                    last_status = excluded.last_status
                """,
                (phone, bot_key, now, now if success else 0.0, next_at, status, int(success)),
            )

    # ---------- 结果缓存与历史清理 ----------

    async def get_cache(self, cache_key: str) -> CachedResult | None:
        row = await self.fetchone(
            "SELECT * FROM result_cache WHERE cache_key=? AND expires_at>?",
            (cache_key, time.time()),
        )
        if not row:
            return None
        return CachedResult(
            result_type=row["result_type"],
            text=row["result_text"] or "",
            file_path=row["file_path"],
            file_name=row["file_name"],
        )

    async def set_cache(self, cache_key: str, item: CachedResult, ttl: int) -> None:
        expires_at = time.time() + ttl
        async with self.tx() as c:
            await c.execute(
                """
                INSERT INTO result_cache(cache_key, result_type, result_text, file_path, file_name, expires_at)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    result_type = excluded.result_type,
                    result_text = excluded.result_text,
                    file_path = excluded.file_path,
                    file_name = excluded.file_name,
                    expires_at = excluded.expires_at
                """,
                (cache_key, item.result_type, item.text, item.file_path, item.file_name, expires_at),
            )

    async def purge_expired_cache(self, cache_dir: Path, *, orphan_grace_seconds: float = 3600.0) -> int:
        now = time.time()
        grace = max(0.0, orphan_grace_seconds)
        file_cutoff = now - grace
        cutoff_day = beijing_date(now - 30 * 86400)
        async with self.tx() as c:
            async with c.execute(
                "SELECT file_path, expires_at FROM result_cache WHERE expires_at<=? AND file_path IS NOT NULL",
                (now,),
            ) as cur:
                expired_files: dict[Path, float] = {}
                for r in await cur.fetchall():
                    if not r[0]:
                        continue
                    p = Path(r[0])
                    exp = float(r[1])
                    if p not in expired_files or exp > expired_files[p]:
                        expired_files[p] = exp
            # 过期行本身就是 expires_at 的持久元数据：若立即删除，后续周期清理只能
            # 退回按 mtime 判断孤儿文件，可能把刚过期、仍在宽限期内的文件提前删掉。
            # 仅删除已超过宽限期的行；get_cache 始终按 expires_at>now 过滤，不会命中过期行。
            await c.execute("DELETE FROM result_cache WHERE expires_at<?", (file_cutoff,))
            await c.execute("DELETE FROM jr_usage WHERE usage_date<?", (cutoff_day,))
            async with c.execute(
                "SELECT file_path FROM result_cache WHERE expires_at>? AND file_path IS NOT NULL",
                (now,),
            ) as cur:
                active = {Path(r[0]).resolve() for r in await cur.fetchall() if r[0]}

        return await asyncio.to_thread(
            _cleanup_cache_files_sync, cache_dir, expired_files, active, grace
        )
