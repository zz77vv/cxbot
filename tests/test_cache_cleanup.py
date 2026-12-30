"""缓存文件生命周期、过期宽限期与 jr_usage 保留边界回归测试。"""
from __future__ import annotations

import errno
import uuid
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

from bot import db as db_module
from bot.db import BEIJING_TZ, CachedResult, Database, beijing_date


NOW = 1_800_000_000.0
GRACE = 100.0


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    value = _Clock(NOW)
    monkeypatch.setattr(db_module, "time", value)
    return value


@asynccontextmanager
async def _opened_db(tmp_path):
    db = await Database(tmp_path / "data" / "bot.db").open()
    try:
        yield db
    finally:
        await db.close()


def _file(path, data: bytes = b"cached-data", *, mtime: float) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


async def _insert_file_row(db: Database, key: str, path, expires_at: float) -> None:
    async with db.tx() as conn:
        await conn.execute(
            "INSERT INTO result_cache"
            "(cache_key, result_type, result_text, file_path, file_name, expires_at) "
            "VALUES(?, 'file', '', ?, 'result.bin', ?)",
            (key, str(path), expires_at),
        )


async def _cache_keys(db: Database) -> set[str]:
    rows = await db.fetchall("SELECT cache_key FROM result_cache")
    return {row["cache_key"] for row in rows}


async def test_expired_file_uses_expiry_grace_not_mtime(tmp_path, clock):
    """单次清理中，刚过期（含恰好到达宽限边界）保留，超过边界才删。"""
    cache = tmp_path / "cache"
    within = _file(cache / uuid.uuid4().hex / "result.bin", mtime=NOW - 10_000)
    beyond = _file(cache / uuid.uuid4().hex / "result.bin", mtime=NOW)  # 新鲜 mtime 不延长过期引用

    async with _opened_db(tmp_path) as db:
        await _insert_file_row(db, "jr:within", within, NOW - GRACE)
        await _insert_file_row(db, "jr:beyond", beyond, NOW - GRACE - 1)

        deleted = await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE)

        assert deleted == 1
        assert within.is_file() and within.parent.is_dir()
        assert not beyond.exists()
        # 宽限期内的过期行暂充 expiry 墓碑；超过宽限期的行才删。
        assert await _cache_keys(db) == {"jr:within"}


async def test_repeated_purges_keep_expired_file_until_expiry_grace(tmp_path, clock):
    """周期清理不能因过期行被删而改用 mtime，提前删掉仍在 expires_at 宽限期内的文件。"""
    cache = tmp_path / "cache"
    ttl = 300.0
    path = _file(cache / uuid.uuid4().hex / "result.bin", mtime=NOW)
    async with _opened_db(tmp_path) as db:
        await db.set_cache(
            "jr:scheduled",
            CachedResult("file", file_path=str(path), file_name="result.bin"),
            int(ttl),
        )
        expiry = NOW + ttl

        clock.now = expiry + 1
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        assert path.is_file()
        assert await _cache_keys(db) == {"jr:scheduled"}

        # 第二轮周期清理仍在 expires_at + grace 内；此时 mtime 已超过 grace。
        clock.now = expiry + GRACE - 1
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        assert path.is_file(), "数据库过期行已删除，但文件仍处于 expires_at 宽限期内"
        assert await _cache_keys(db) == {"jr:scheduled"}

        clock.now = expiry + GRACE + 1
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 1
        assert not path.exists()
        assert await _cache_keys(db) == set()


async def test_request_holding_expired_cache_path_survives_grace(tmp_path, clock):
    """请求到期前拿到文件路径；到期后清理保留宽限期，超过宽限期后再清可删。"""
    cache = tmp_path / "cache"
    path = _file(cache / uuid.uuid4().hex / "result.bin", b"download-me", mtime=NOW)
    ttl = 120.0
    expiry = NOW + ttl

    async with _opened_db(tmp_path) as db:
        await db.set_cache(
            "hw:inflight",
            CachedResult("file", file_path=str(path), file_name="result.bin"),
            int(ttl),
        )

        clock.now = expiry - 1
        cached = await db.get_cache("hw:inflight")
        assert cached is not None and cached.file_path == str(path)
        held_path = cached.file_path

        clock.now = expiry + 1
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        assert await db.get_cache("hw:inflight") is None
        assert await _cache_keys(db) == {"hw:inflight"}
        with open(held_path, "rb") as handle:
            assert handle.read() == b"download-me"

        clock.now = expiry + GRACE + 1
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 1
        assert not path.exists()
        assert await _cache_keys(db) == set()


async def test_orphan_files_use_mtime_grace(tmp_path, clock):
    cache = tmp_path / "cache"
    young = _file(cache / uuid.uuid4().hex / "result.txt", mtime=NOW - GRACE)
    old = _file(cache / uuid.uuid4().hex / "hw_result.txt", mtime=NOW - GRACE - 1)

    async with _opened_db(tmp_path) as db:
        deleted = await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE)
        assert deleted == 1
        assert young.is_file()
        assert not old.exists()
        assert await _cache_keys(db) == set()


async def test_external_file_is_not_an_orphan_or_deletable_cache(tmp_path, clock):
    """即使数据库行已过期并指向 CACHE_DIR 外，也不能删除外部文件。"""
    cache = tmp_path / "cache"
    cache.mkdir()
    outside = _file(tmp_path / "outside" / "precious.bin", mtime=NOW - 10_000)

    async with _opened_db(tmp_path) as db:
        await _insert_file_row(db, "jr:escaped", outside, NOW - GRACE - 100)
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        assert outside.read_bytes() == b"cached-data"
        assert await _cache_keys(db) == set()


def _symlink_or_skip(link, target, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in {
            errno.EPERM,
            errno.EACCES,
            errno.ENOTSUP,
        }:
            pytest.skip("当前运行用户或文件系统不允许创建符号链接")
        raise


async def test_symlink_entries_and_external_targets_are_not_deleted(tmp_path, clock):
    cache = tmp_path / "cache"
    cache.mkdir()
    outside_file = _file(tmp_path / "outside" / "target.bin", mtime=NOW - 10_000)
    outside_dir = tmp_path / "outside-dir"
    outside_in_dir = _file(outside_dir / "result.bin", mtime=NOW - 10_000)
    file_link = cache / uuid.uuid4().hex / "result.txt"
    file_link.parent.mkdir()
    dir_link = cache / uuid.uuid4().hex
    _symlink_or_skip(file_link, outside_file)
    _symlink_or_skip(dir_link, outside_dir, directory=True)

    async with _opened_db(tmp_path) as db:
        # 文件链接本身即使出现在过期候选里也不删；目录链接下的外部文件不是孤儿。
        assert (
            db_module._cleanup_cache_files_sync(
                cache,
                {file_link: NOW - GRACE - 100},
                set(),
                GRACE,
            )
            == 0
        )
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        assert file_link.is_symlink()
        assert dir_link.is_symlink()
        assert outside_file.read_bytes() == b"cached-data"
        assert outside_in_dir.read_bytes() == b"cached-data"


async def test_only_generated_paths_are_pruned(tmp_path, clock):
    cache = tmp_path / "cache"
    folder = cache / uuid.uuid4().hex
    old = NOW - GRACE - 1
    owned = _file(folder / "result.txt", mtime=old)
    other = _file(cache / uuid.uuid4().hex / "result.bin", mtime=old)
    keep = [_file(p, mtime=old) for p in (
        folder / "notes.txt", folder / "nested" / "result.bin", cache / "main.py",
        cache / "docs" / "result.txt", cache / "result.bin", tmp_path / "neighbor.bin",
    )]
    async with _opened_db(tmp_path) as db:
        for i, path in enumerate(keep):
            await _insert_file_row(db, f"jr:foreign{i}", path, old)
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 2
        assert not owned.exists() and not other.parent.exists()
        assert all(p.is_file() for p in keep)


async def test_unsafe_root_is_ignored(tmp_path, clock):
    root = tmp_path / "bot"
    path = _file(root / uuid.uuid4().hex / "result.bin", mtime=NOW - 10000)
    assert db_module._cleanup_cache_files_sync(root, {path: 1}, set()) == 0
    assert path.is_file()


async def test_active_row_protects_file_also_referenced_by_expired_row(tmp_path, clock):
    cache = tmp_path / "cache"
    shared = _file(cache / uuid.uuid4().hex / "result.bin", mtime=NOW - 10_000)
    active_expiry = NOW + 500

    async with _opened_db(tmp_path) as db:
        await _insert_file_row(db, "jr:expired-alias", shared, NOW - 1)
        await _insert_file_row(db, "jr:active-owner", shared, active_expiry)

        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        assert shared.is_file()
        assert await _cache_keys(db) == {"jr:expired-alias", "jr:active-owner"}

        clock.now = active_expiry + GRACE + 1
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 1
        assert not shared.exists()
        assert await _cache_keys(db) == set()


async def test_multiple_expired_rows_for_same_path_use_latest_expiry(tmp_path, clock):
    cache = tmp_path / "cache"
    retained = _file(cache / uuid.uuid4().hex / "result.bin", mtime=NOW - 10_000)
    removed = _file(cache / uuid.uuid4().hex / "result.bin", mtime=NOW - 10_000)
    async with _opened_db(tmp_path) as db:
        # 两行的过期时刻不同：共享文件必须按较晚的 expires_at 保留。
        await _insert_file_row(db, "jr:retained-old", retained, NOW - 500)
        await _insert_file_row(db, "jr:retained-new", retained, NOW - GRACE)
        await _insert_file_row(db, "jr:removed-old", removed, NOW - 500)
        await _insert_file_row(db, "jr:removed-new", removed, NOW - GRACE - 1)

        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 1
        assert retained.is_file()
        assert not removed.exists()
        assert await _cache_keys(db) == {"jr:retained-new"}


async def test_jr_usage_cutoff_uses_beijing_calendar_day(tmp_path, clock):
    cache = tmp_path / "cache"
    # 北京时间 2026-04-01 00:05，此时 UTC 仍是 2026-03-31；30 天前分别为 03-02 / 03-01。
    now = datetime(2026, 3, 31, 16, 5, tzinfo=timezone.utc).timestamp()
    clock.now = now
    assert beijing_date(now) == "2026-04-01"
    assert datetime.fromtimestamp(now, timezone.utc).date().isoformat() == "2026-03-31"
    assert beijing_date(now - 30 * 86400) == "2026-03-02"
    days = ["2026-02-28", "2026-03-01", "2026-03-02", "2026-03-03", "2026-04-01"]

    async with _opened_db(tmp_path) as db:
        async with db.tx() as conn:
            await conn.executemany(
                "INSERT INTO jr_usage(phone, usage_date, used_count) VALUES(?, ?, 1)",
                [("10001", day) for day in days],
            )

        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        rows = await db.fetchall("SELECT usage_date FROM jr_usage ORDER BY usage_date")
        assert [row["usage_date"] for row in rows] == days[2:]

        # 跨过北京日界：新的一天的 cutoff 为 03-03，早于/等于边界外的日期才清除。
        clock.now = datetime(2026, 4, 2, 0, 0, tzinfo=BEIJING_TZ).timestamp()
        assert await db.purge_expired_cache(cache, orphan_grace_seconds=GRACE) == 0
        rows = await db.fetchall("SELECT usage_date FROM jr_usage ORDER BY usage_date")
        assert [row["usage_date"] for row in rows] == days[3:]
