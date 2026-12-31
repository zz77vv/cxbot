"""核武器 (@hewuqi) 查询服务：严格串行、盒能不足自动换号并短期记忆、解耦全局信号量。"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from telethon.errors import FloodWaitError
from telethon.tl.types import KeyboardButtonCallback

from .config import Config
from .db import CachedResult, Database, make_cache_key
from .query_log import QueryTrace, finish_trace, normalize_request_id, query_fingerprint
from .targets import HW
from .userbots import Account, AccountState, AccountUnavailable, UserbotPool, wait_reply

log = logging.getLogger(__name__)

RESULT_WAIT = 90.0
EXPORT_WAIT = 120.0
BUSY_WAIT_TIMEOUT = 20.0
BUSY_POLL_INTERVAL = 1.5
INSUFFICIENT_COOLDOWN = 900.0  # 盒能不足的账号 15 分钟内跳过，避免批量反复踩坑
HW_EMPTY_SENTINEL = "__HW_EMPTY__"
CHARGE_LINE_RE = re.compile(r"消耗\s*[0-9]+\s*盒能")
POSITIVE_CHARGE_RE = re.compile(r"消耗\s*[1-9][0-9]*\s*盒能")
POSITIVE_HIT_RE = re.compile(r"命中\s*[1-9][0-9]*\s*条")
ZERO_HIT_RE = re.compile(r"命中\s*0\s*条")
REFUND_LINE_RE = re.compile(r"已退还\s*[0-9]+\s*盒能")
HW_EMPTY_KEYWORDS = ("未找到匹配数据", "未找到相关信息", "未查询到", "查无结果", "暂无匹配", "暂无数据")
USAGE_ERROR_RE = re.compile(
    r"^\s*(?:[❌⚠️ℹ️📝]\s*)*(?:用法\s*[:：]|参数错误|格式错误|命令格式|未知命令|不支持的命令)"
)
EXPORT_LABEL_STRIP_RE = re.compile(r"^[^\u4e00-\u9fffA-Za-z0-9]+")
INSUFFICIENT_RE = re.compile(
    r"^\s*(?:[❌⚠️💰💲]\s*)*(?:(?:账户|当前|您的)\s*)*(?:盒能|余额|积分)不足(?:[\s，。！!：:]|$)"
)
STATUS_MARKERS = ("数据查询中", "正在查询", "快捷查询完成", "安全验证", "请先验证", "请输入验证码")
HELP_MARKERS = (
    "使用帮助",
    "查询帮助",
    "操作帮助",
    "核武器帮助",
    "帮助信息",
    "帮助中心",
    "帮助说明",
    "操作说明",
    "使用说明",
    "查询说明",
    "功能说明",
    "查询方式",
    "支持多行",
    "查询示例",
    "使用示例",
    "操作示例",
    "查询教程",
    "使用教程",
    "操作教程",
    "查询指南",
    "使用指南",
    "操作指南",
)
HELP_HEADLINE_RE = re.compile(r"^(?:核武器)?\s*(?:查询|使用|操作)?\s*帮助\s*(?:[：:]|$)")
SEND_CX_RE = re.compile(r"发送\s*/\s*cx", re.IGNORECASE)
HELP_MARKERS_CASED = tuple(marker.casefold() for marker in HELP_MARKERS)

ProgressCallback = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class HWResult:
    ok: bool
    kind: str = "text"  # text | file | empty | error
    text: str = ""
    file_path: str | None = None
    file_name: str | None = None
    reason: str = ""
    fatal_batch: bool = False
    from_cache: bool = False


def find_hw_export_button(msg) -> tuple[int, int] | None:
    matches: list[tuple[int, int]] = []
    for r, row in enumerate(getattr(msg, "buttons", None) or []):
        for c, btn in enumerate(row):
            raw = getattr(btn, "button", btn)
            raw_text = (getattr(raw, "text", "") or "").strip()
            label = EXPORT_LABEL_STRIP_RE.sub("", raw_text).strip()
            if (
                isinstance(raw, KeyboardButtonCallback)
                and not getattr(raw, "requires_password", False)
                and label in {"导出", "导出数据"}
            ):
                matches.append((r, c))
    return matches[0] if len(matches) == 1 else None


def is_hw_empty(msg) -> bool:
    """识别核武器空结果（如 命中0条 / 未找到匹配数据 / 已退还XX盒能），即使附带导出按钮也不再盲点导出。"""
    text = (getattr(msg, "text", "") or "").strip()
    if not text or getattr(msg, "document", None):
        return False
    if is_hw_insufficient(msg):
        return False
    if POSITIVE_HIT_RE.search(text) or POSITIVE_CHARGE_RE.search(text):
        return False
    if ZERO_HIT_RE.search(text):
        return True
    if any(kw in text for kw in HW_EMPTY_KEYWORDS):
        return True
    return bool(REFUND_LINE_RE.search(text))


def format_hw_empty_text(msg) -> str:
    text = (getattr(msg, "text", "") or "").strip()
    refund = REFUND_LINE_RE.search(text)
    if refund:
        return f"查询空（未找到匹配数据，{refund.group(0)}）"
    return "查询空"


def extract_hw_usage_error(msg) -> str:
    """识别核武器命令用法/参数错误提示（如 用法: /bq ...），立即回传用户而非干等超时。"""
    text = (getattr(msg, "text", "") or "").strip()
    if not text or getattr(msg, "media", None) or find_hw_export_button(msg) is not None:
        return ""
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if USAGE_ERROR_RE.match(first_line):
        return text
    return ""


def _is_hw_txt_document(msg) -> bool:
    fname = (getattr(getattr(msg, "file", None), "name", "") or "").lower()
    return bool(getattr(msg, "document", None) and fname.endswith(".txt"))


def _looks_like_help_line(line: str) -> bool:
    """只把标题/说明区中以帮助词开头的行识别为帮助，避免结果正文里的“详见使用说明”被误杀。"""
    match = re.search(r"[0-9a-z\u4e00-\u9fff]", line, re.IGNORECASE)
    if not match:
        return False
    cleaned = " ".join(line[match.start():].split()).casefold()
    if not cleaned:
        return False
    if HELP_HEADLINE_RE.match(cleaned):
        return True
    if SEND_CX_RE.match(cleaned):
        return True
    return any(cleaned.startswith(marker) for marker in HELP_MARKERS_CASED)


def extract_hw_text(msg) -> str:
    text = getattr(msg, "text", "") or ""
    stripped = text.strip()
    if not stripped or getattr(msg, "media", None):
        return ""
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) < 2:
        return ""
    # 帮助词只检查标题/状态区（前三条非空行）且要求位于行首；
    # 正常结果正文中的“详见使用说明”“支持多行批量”等说明文字不影响提取。
    if any(_looks_like_help_line(line) for line in lines[:3]):
        return ""
    first = lines[0]
    if any(m in line for line in lines[:2] for m in STATUS_MARKERS):
        return ""
    if is_hw_insufficient(msg):
        return ""
    body = "\n".join(lines[1:]).strip()
    if not body:
        return ""
    if ("查询结果" in first and "\n" in text) or CHARGE_LINE_RE.search(text):
        return text.strip()
    return ""


def is_hw_insufficient(msg) -> bool:
    text = getattr(msg, "text", "") or ""
    return any(INSUFFICIENT_RE.match(line.strip()) for line in text.splitlines() if line.strip())


def _reply_to_id(msg) -> int | None:
    rid = getattr(msg, "reply_to_msg_id", None)
    if rid is not None:
        return rid
    return getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)


class HWService:
    def __init__(self, cfg: Config, pool: UserbotPool, balances=None, db: Database | None = None):
        self.cfg = cfg
        self.pool = pool
        self.balances = balances
        self.db = db
        self.lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._inflight_key: str | None = None
        self._inflight_future: asyncio.Future[HWResult] | None = None
        self._insufficient_until: dict[str, float] = {}
        self._last_used: dict[str, float] = {}

    def clear_insufficient(self, phone: str) -> None:
        self._insufficient_until.pop(phone, None)

    def _is_in_insufficient_cooldown(self, phone: str) -> bool:
        return self._insufficient_until.get(phone, 0.0) > time.monotonic()

    @staticmethod
    def _cache_item(result: HWResult) -> CachedResult:
        if result.kind == "file" and result.file_path:
            return CachedResult("file", file_path=result.file_path, file_name=result.file_name)
        if result.kind == "empty":
            return CachedResult("text", text=f"{HW_EMPTY_SENTINEL}:{result.text or '查询空'}")
        return CachedResult("text", text=result.text)

    async def _get_cached(self, cache_key: str) -> HWResult | None:
        if self.db is None or self.cfg.hw_cache_ttl <= 0:
            return None
        try:
            cached = await self.db.get_cache(cache_key)
        except Exception as exc:
            log.warning("HW缓存读取异常", exc_info=exc)
            return None
        if cached is None:
            return None
        if cached.result_type == "file":
            if cached.file_path:
                try:
                    path = Path(cached.file_path).resolve()
                    cache_root = self.cfg.cache_dir.resolve()
                except OSError:
                    return None
                if path.is_relative_to(cache_root) and path.is_file():
                    return HWResult(
                        ok=True,
                        kind="file",
                        file_path=str(path),
                        file_name=cached.file_name or "查询结果.txt",
                        from_cache=True,
                    )
            return None
        if cached.text:
            if cached.text.startswith(f"{HW_EMPTY_SENTINEL}:"):
                body = cached.text.split(":", 1)[1] or "查询空"
                return HWResult(ok=True, kind="empty", text=body, from_cache=True)
            return HWResult(ok=True, kind="text", text=cached.text, from_cache=True)
        return None

    async def _store_cached(self, cache_key: str, result: HWResult) -> None:
        if self.db is None or self.cfg.hw_cache_ttl <= 0 or not result.ok:
            return
        if result.kind == "text" and not (result.text or "").strip():
            return
        if result.kind == "file" and not result.file_path:
            return
        ttl = min(60, self.cfg.hw_cache_ttl) if result.kind == "empty" else self.cfg.hw_cache_ttl
        try:
            await self.db.set_cache(cache_key, self._cache_item(result), ttl)
        except Exception as exc:
            log.warning("HW缓存写入异常", exc_info=exc)

    def _settle_inflight(
        self,
        cache_key: str,
        future: asyncio.Future[HWResult],
        result: HWResult,
    ) -> None:
        """同步注销并唤醒等待者；事件循环内无 await，取消不会打断清理。"""
        if self._inflight_future is future:
            self._inflight_key = None
            self._inflight_future = None
        if not future.done():
            future.set_result(result)

    @property
    def is_busy(self) -> bool:
        """是否有首查在途/排队（供批量入口做快速忙碌提示）。"""
        return self.lock.locked() or self._inflight_future is not None

    async def _wait_inflight(self, future: asyncio.Future[HWResult], trace: QueryTrace) -> HWResult:
        """等待同键首查；shield 保证等待者取消或超时不会取消共享查询。"""
        try:
            result = await asyncio.wait_for(
                asyncio.shield(future), timeout=BUSY_WAIT_TIMEOUT
            )
        except TimeoutError:
            trace.error = "inflight_timeout"
            return HWResult(
                ok=False,
                kind="error",
                reason="等待相同内容的核武器查询超时，请稍后再试。",
            )
        if result.ok:
            trace.path = "coalesced"
        else:
            trace.error = "inflight_failed"
        return result

    async def _download_txt(self, client, message) -> tuple[Path, str]:
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        out_dir = self.cfg.cache_dir / uuid.uuid4().hex
        out_dir.mkdir(parents=True, exist_ok=False)
        target = out_dir / "hw_result.txt"
        raw_name = (getattr(getattr(message, "file", None), "name", "") or "").strip()
        raw_name = re.split(r"[\\/]", raw_name)[-1].strip() or f"hw_{message.id}.txt"
        async with self.pool.rpc_slot():
            downloaded = await asyncio.wait_for(
                client.download_media(message, file=str(target)), self.cfg.export_timeout
            )
        actual = Path(downloaded or target).resolve()
        if actual != target.resolve() or not actual.is_file():
            raise FileNotFoundError("HWQ 导出文件下载失败")
        return actual, raw_name

    async def _query_with_account(
        self,
        account: Account,
        text: str,
        on_progress: ProgressCallback | None,
        trace: QueryTrace | None = None,
    ) -> tuple[HWResult | None, str]:
        """返回 (HWResult|None, outcome)，outcome 为 done/insufficient/busy。

        只有上游明确提示盒能不足才是 insufficient；账号锁被抢占等暂忙情况是 busy，
        调用方不把它计入余额不足，也不会永久跳过该账号。仅短时占用 rpc_slot。
        """
        if trace is not None:
            trace.attempts += 1
            trace.account_tail = account.phone[-4:]
        try:
            async with self.pool.hold_account(account, wait=False) as client:
                if on_progress:
                    await on_progress(f"📤 正在查询核武器（尾号 {account.phone[-4:]}）…")
                async with self.pool.rpc_slot():
                    sent = await asyncio.wait_for(
                        client.send_message(HW.username, text), self.cfg.reply_timeout
                    )
                sender = getattr(getattr(sent, "peer_id", None), "user_id", None)

                def _candidate(m) -> bool:
                    if sender is not None and getattr(m, "sender_id", None) != sender:
                        return False
                    rid = _reply_to_id(m)
                    if rid is not None and rid != sent.id:
                        return False
                    headline = (getattr(m, "text", "") or "").lstrip().partition("\n")[0]
                    if any(mk in headline for mk in STATUS_MARKERS):
                        return False
                    if (
                        is_hw_empty(m)
                        or _is_hw_txt_document(m)
                        or find_hw_export_button(m) is not None
                        or is_hw_insufficient(m)
                        or bool(extract_hw_usage_error(m))
                    ):
                        return True
                    return bool(extract_hw_text(m))

                reply = await wait_reply(
                    client,
                    HW.username,
                    sent.id,
                    _candidate,
                    RESULT_WAIT,
                    rpc_timeout=self.cfg.reply_timeout,
                    rpc_slot=self.pool.rpc_slot,
                )
                self._last_used[account.phone] = time.monotonic()
                if reply is None:
                    if trace is not None:
                        trace.error = "wait_reply_timeout"
                    return HWResult(ok=False, kind="error", reason="等待核武器回复超时。"), "done"

                btn = find_hw_export_button(reply)
                extracted = extract_hw_text(reply) if btn is None else ""
                if btn is None and not extracted and is_hw_insufficient(reply):
                    self._insufficient_until[account.phone] = time.monotonic() + INSUFFICIENT_COOLDOWN
                    if self.balances is not None:
                        self.balances.set_cached(account.phone, HW.key, 0)
                    return None, "insufficient"

                # 空结果优先拦截（即使上游仍附带导出按钮也不再盲点导出）
                if is_hw_empty(reply):
                    if trace is not None:
                        trace.path = "empty"
                    return HWResult(ok=True, kind="empty", text=format_hw_empty_text(reply)), "done"

                usage_err = extract_hw_usage_error(reply)
                if usage_err:
                    if trace is not None:
                        trace.error = "usage_error"
                    return HWResult(ok=False, kind="error", reason=usage_err), "done"

                if _is_hw_txt_document(reply):
                    if trace is not None:
                        trace.path = "direct_file"
                    path, name = await self._download_txt(client, reply)
                    if self.balances is not None:
                        self.balances.invalidate(account.phone, HW.key)
                    return HWResult(ok=True, kind="file", file_path=str(path), file_name=name), "done"

                if btn is not None:
                    if trace is not None:
                        trace.path = "export"
                    if on_progress:
                        await on_progress("📥 正在导出核武器 TXT 结果…")
                    async with self.pool.rpc_slot():
                        history = await asyncio.wait_for(
                            client.get_messages(HW.username, limit=1), self.cfg.reply_timeout
                        )
                        baseline = max([reply.id, *(m.id for m in history)])
                        try:
                            await asyncio.wait_for(reply.click(*btn), self.cfg.reply_timeout)
                        except TimeoutError:
                            pass

                    def _is_txt(m) -> bool:
                        if sender is not None and getattr(m, "sender_id", None) != sender:
                            return False
                        rid = _reply_to_id(m)
                        if rid is not None and rid not in (sent.id, reply.id):
                            return False
                        fname = (getattr(getattr(m, "file", None), "name", "") or "").lower()
                        return bool(getattr(m, "document", None) and fname.endswith(".txt"))

                    file_msg = await wait_reply(
                        client,
                        HW.username,
                        baseline,
                        _is_txt,
                        EXPORT_WAIT,
                        rpc_timeout=self.cfg.reply_timeout,
                        rpc_slot=self.pool.rpc_slot,
                    )
                    if file_msg is None:
                        if trace is not None:
                            trace.error = "export_txt_timeout"
                        return HWResult(ok=False, kind="error", reason="等待核武器导出 TXT 超时。"), "done"
                    path, name = await self._download_txt(client, file_msg)
                    if self.balances is not None:
                        self.balances.invalidate(account.phone, HW.key)
                    return HWResult(ok=True, kind="file", file_path=str(path), file_name=name), "done"

                if not extracted:
                    if trace is not None:
                        trace.error = "unrecognized_reply"
                    return HWResult(ok=False, kind="error", reason="核武器回复格式无法识别，请稍后重试。"), "done"
                if self.balances is not None:
                    self.balances.invalidate(account.phone, HW.key)
                if trace is not None:
                    trace.path = "text"
                return HWResult(ok=True, kind="text", text=extracted), "done"
        except AccountUnavailable:
            return None, "busy"
        except FloodWaitError as exc:
            if trace is not None:
                trace.error = "flood_wait"
            return HWResult(ok=False, kind="error", reason=f"触发电报限流({exc.seconds}s)。", fatal_batch=True), "done"
        except Exception as exc:
            if trace is not None:
                trace.error = f"exception:{type(exc).__name__}"
            log.warning("HWQ 查询异常 phone_tail=%s", account.phone[-4:], exc_info=exc)
            return HWResult(ok=False, kind="error", reason=f"查询异常({type(exc).__name__})。"), "done"

    async def query(
        self,
        text: str,
        *,
        on_progress: ProgressCallback | None = None,
        request_id: str | None = None,
    ) -> HWResult:
        text = (text or "").strip()
        trace = QueryTrace(
            kind="hw",
            query_hash=query_fingerprint(text),
            request_id=normalize_request_id(request_id),
        )
        res: HWResult | None = None
        try:
            res = await self._query_entry(text, trace=trace, on_progress=on_progress)
            return res
        except asyncio.CancelledError:
            trace.error = trace.error or "cancelled"
            finish_trace(trace, HWResult(ok=False, kind="error", reason="已取消"))
            raise
        except Exception as exc:
            trace.error = trace.error or f"exception:{type(exc).__name__}"
            finish_trace(trace, HWResult(ok=False, kind="error", reason="查询异常"))
            raise
        finally:
            if res is not None:
                finish_trace(trace, res)

    async def _query_entry(
        self,
        text: str,
        *,
        trace: QueryTrace,
        on_progress: ProgressCallback | None = None,
    ) -> HWResult:
        if not text:
            trace.error = "empty_query"
            return HWResult(ok=False, kind="error", reason="查询内容不能为空。")
        cache_key = make_cache_key("hw", text)
        async with self._state_lock:
            cached = await self._get_cached(cache_key)
            if cached is not None:
                trace.cache_hit = True
                trace.path = "cache"
                return cached
            pending = self._inflight_future
            if pending is not None and self._inflight_key == cache_key:
                leader_future = None
            else:
                if pending is not None or self.lock.locked():
                    trace.error = "busy"
                    return HWResult(
                        ok=False, kind="error", reason="已有核武器查询进行中，请稍候。"
                    )
                leader_future = asyncio.get_running_loop().create_future()
                pending = leader_future
                self._inflight_key = cache_key
                self._inflight_future = leader_future

        if leader_future is None:
            return await self._wait_inflight(pending, trace)

        try:
            async with self.lock:
                res = await self._query_locked(text, on_progress, trace)
                if res.ok:
                    await self._store_cached(cache_key, res)
        except asyncio.CancelledError:
            self._settle_inflight(
                cache_key,
                leader_future,
                HWResult(
                    ok=False,
                    kind="error",
                    reason="相同内容的核武器查询已取消，请重试。",
                ),
            )
            raise
        except BaseException:
            self._settle_inflight(
                cache_key,
                leader_future,
                HWResult(
                    ok=False,
                    kind="error",
                    reason="相同内容的核武器查询异常，请重试。",
                ),
            )
            raise
        else:
            self._settle_inflight(cache_key, leader_future, res)
            return res

    async def _query_locked(
        self,
        text: str,
        on_progress: ProgressCallback | None,
        trace: QueryTrace,
    ) -> HWResult:
        deadline = time.monotonic() + BUSY_WAIT_TIMEOUT
        notified_busy = False
        tried: set[str] = set()
        insufficient_count = 0
        busy_seen = False
        while True:
            online = [
                acc for acc in self.pool.accounts.values()
                if acc.state == AccountState.ONLINE
            ]
            if not online:
                trace.error = "no_online_accounts"
                return HWResult(ok=False, kind="error", reason="当前没有在线的协议号。", fatal_batch=True)

            eligible = [acc for acc in online if not self._is_in_insufficient_cooldown(acc.phone)]
            if not eligible:
                if insufficient_count:
                    break
                trace.error = "all_insufficient"
                return HWResult(
                    ok=False,
                    kind="error",
                    reason="所有在线协议号近期均提示盒能不足（15 分钟内自动跳过；可发 /jf 刷新余额解除）。",
                    fatal_batch=True,
                )

            remaining = [acc for acc in eligible if acc.phone not in tried]
            if not remaining:
                break

            idle = [acc for acc in remaining if not acc.lock.locked()]
            if idle:
                meta_map: dict[str, dict] = {}
                if self.db is not None and hasattr(self.db, "all_account_meta"):
                    try:
                        meta_map = await self.db.all_account_meta()
                    except Exception:
                        meta_map = {}

                def _sort_key(acc: Account) -> tuple[int, int, float, int]:
                    meta = meta_map.get(acc.phone, {})
                    # 尽量保留未封禁的巨人会员/主力号给 /jr，优先使用其余协议号分摊 /hw 流量
                    preserve_for_jr = 1 if (
                        meta.get("jr_membership") == "member" and not meta.get("jr_banned")
                    ) else 0
                    last_used = self._last_used.get(acc.phone, 0.0)
                    if self.balances is not None:
                        cached = self.balances.peek_cached(acc.phone, HW.key)
                        if cached is None:
                            return (preserve_for_jr, 1, last_used, 0)
                        if cached > 0:
                            return (preserve_for_jr, 0, last_used, -cached)
                        return (preserve_for_jr, 2, last_used, 0)
                    return (preserve_for_jr, 1, last_used, 0)

                idle.sort(key=_sort_key)

                for acc in idle:
                    res, outcome = await self._query_with_account(acc, text, on_progress, trace)
                    if res is not None:
                        return res
                    if outcome == "insufficient":
                        tried.add(acc.phone)
                        insufficient_count += 1
                        if on_progress:
                            await on_progress(f"⚠️ 尾号 {acc.phone[-4:]} 盒能不足，自动尝试下一个协议号…")
                    else:
                        # busy/账号锁被抢占：不加入 tried、不计入余额不足，下一轮可重试。
                        busy_seen = True
                continue

            if time.monotonic() >= deadline:
                if insufficient_count:
                    break
                trace.error = "accounts_busy"
                return HWResult(ok=False, kind="error", reason="在线协议号持续忙碌，请稍后再试。", fatal_batch=True)
            if on_progress and not notified_busy:
                await on_progress("⏳ 协议号正忙（如后台签到/查询），短暂等待空闲账号…")
                notified_busy = True
            await asyncio.sleep(min(BUSY_POLL_INTERVAL, max(0.05, deadline - time.monotonic())))

        if insufficient_count:
            trace.error = "all_insufficient"
            reason = "所有可用协议号盒能不足。"
            if busy_seen:
                reason = "部分协议号盒能不足，其余协议号持续忙碌，请稍后再试。"
            return HWResult(
                ok=False,
                kind="error",
                reason=reason,
                fatal_batch=True,
            )
        trace.error = "no_account"
        return HWResult(ok=False, kind="error", reason="未能找到可用协议号执行核武器查询。", fatal_batch=True)
