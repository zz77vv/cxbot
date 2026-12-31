"""巨人 (@jrsgk) 查询全流程：缓存 → 选号/冷却 → 全自动OCR验证 → 购买 → 导出优先+翻页降级。"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable

from telethon.errors import FloodWaitError

from .balance import BalanceService
from .config import Config
from .db import BEIJING_TZ, CachedResult, Database, beijing_date, make_cache_key
from .ocr import OCRError, OCRService, extract_captcha_candidates
from .query_log import QueryTrace, finish_trace, normalize_request_id, query_fingerprint
from .targets import (
    JR,
    JR_BANNED_KEYWORDS,
    JR_BUY_AMOUNTS,
    JR_EXPORT_KEYWORDS,
    JR_FREE_COOLDOWN_SECONDS,
    JR_FREE_DAILY_LIMIT,
    JR_FREE_EXPORT_KEYWORDS,
    JR_MAX_BUY_PRICE,
    JR_MAX_PAGES,
    JR_NEXT_PAGE_KEYWORDS,
    JR_PAGE_INTERVAL,
    JR_PAGE_TIMEOUT,
    JR_PENDING_KEYWORDS,
    JR_VERIFY_KEYWORDS,
    OCR_MAX_ATTEMPTS,
)
from .userbots import (
    Account,
    AccountState,
    AccountUnavailable,
    UserbotPool,
    find_button,
    msg_signature,
    wait_reply,
)
from .utils import KeyedLocks, utf16_len

log = logging.getLogger(__name__)

JR_PAGE_RE = re.compile(r"(?:第\s*)?(\d+)\s*(?:页\s*[,，、;；/]?\s*共\s*|[/／]\s*(?:共\s*)?)(\d+)\s*页?", re.I)
JR_HEADER_RE = re.compile(
    r"^\s*🔍[\ufe0e\ufe0f]?\s*共\s*(\d+)\s*条\s*信息"
    r"(?:\s*[(（]?\s*" + JR_PAGE_RE.pattern + r"\s*[)）]?)?\s*[:：]?\s*$",
    re.I,
)
_PAGE_LINE_RE = re.compile(r"^\s*[(（]?\s*" + JR_PAGE_RE.pattern + r"\s*[)）]?\s*[:：]?\s*$", re.I)
_COOLDOWN_RE = re.compile(r"查询过于频繁[，,]\s*请\s*(\d{1,6})\s*秒后再试")
ACCOUNT_WAIT_TIMEOUT = 180.0
MEMBERSHIP_RECHECK_INTERVAL = 86400.0
EMPTY_CACHE_SENTINEL = "__JR_EMPTY__"
JR_PREVERIFY_PROBE = "110101199001011234"
_PROBE_AREA_CODES = (
    "110101", "110105", "110108", "120101", "310101", "310104", "310115",
    "320102", "320508", "330102", "330106", "340102", "350102", "370102",
    "410102", "420102", "430102", "440103", "440106", "440303", "440304",
    "500103", "510104", "530102", "610102",
)
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECKS = "10X98765432"


def generate_preverify_probe(rng: random.Random | None = None) -> str:
    """生成随机合法校验位的 18 位探测号，避免多号发送相同固定值触发上游风控。"""
    r = rng or random
    area = r.choice(_PROBE_AREA_CODES)
    year = r.randint(1972, 2001)
    month = r.randint(1, 12)
    day = r.randint(1, 28)
    seq = r.randint(100, 999)
    body = f"{area}{year:04d}{month:02d}{day:02d}{seq:03d}"
    check = _ID_CHECKS[sum(int(ch) * w for ch, w in zip(body, _ID_WEIGHTS)) % 11]
    return body + check

ProgressCallback = Callable[[str], Awaitable[None]]


async def _settle_shielded_task(task: asyncio.Task):
    """等待后台数据库任务落定；外层取消不打断任务，只记录取消并继续等结果。"""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
        except BaseException:
            # 后台任务已异常结束，统一从 task.result() 取回并抛给调用方。
            pass
    return task.result(), cancelled


async def _refund_jr_claim(
    db: Database,
    phone: str,
    usage_day: str,
    *,
    cooldown_token: float | None,
    restore_cooldown: float,
) -> bool:
    """退还未派发请求的额度并恢复预写冷却；返回等待退款期间是否又收到取消。"""
    task = asyncio.create_task(
        db.release_jr_daily_usage(
            phone,
            day=usage_day,
            cooldown_token=cooldown_token,
            restore_cooldown=restore_cooldown,
        )
    )
    _, cancelled = await _settle_shielded_task(task)
    return cancelled


@dataclass(frozen=True)
class PreverifyResult:
    status: str  # passed | already_ok | skipped | cooldown | unavailable | failed | rate_limited | banned
    reason: str = ""


def seconds_until_next_preverify(now: float | None = None, rng: random.Random | None = None) -> float:
    """计算到下一个北京时间 00:05~00:35 随机预验证窗口的等待秒数。"""
    cur_ts = time.time() if now is None else now
    cur_dt = datetime.fromtimestamp(cur_ts, BEIJING_TZ)
    next_midnight = (cur_dt + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    jitter = (rng or random).uniform(0, 1800)
    return max(60.0, (next_midnight.timestamp() + jitter) - cur_ts)


@dataclass(frozen=True)
class JRResult:
    ok: bool
    kind: str = "text"  # text | file | empty | error
    text: str = ""
    file_path: str | None = None
    file_name: str | None = None
    reason: str = ""
    from_cache: bool = False
    partial: bool = False
    fatal_batch: bool = False  # 全局限流或所有账号不可用，批量应立即中止


# ---------------- 纯函数解析器 ----------------

def _first_line(msg) -> str:
    return next((ln.strip() for ln in (getattr(msg, "text", "") or "").splitlines() if ln.strip()), "")


def parse_header(msg) -> tuple[int, int | None, int | None] | None:
    m = JR_HEADER_RE.fullmatch(unicodedata.normalize("NFKC", _first_line(msg)))
    if not m:
        return None
    count, cur, tot = m.groups()
    return int(count), (int(cur) if cur else None), (int(tot) if tot else None)


def is_pending_message(msg) -> bool:
    text = getattr(msg, "text", "") or ""
    return any(k in text for k in JR_PENDING_KEYWORDS)


def parse_cooldown_seconds(msg) -> int | None:
    m = _COOLDOWN_RE.search(getattr(msg, "text", "") or "")
    return max(1, int(m.group(1))) if m else None


class PagesCancelled(asyncio.CancelledError):
    def __init__(self, pages):
        super().__init__()
        self.partial = normalize_full_text("\n\n".join(pages))


_BUY_PREFIX_STRIP_RE = re.compile(r"^[^\u4e00-\u9fffA-Za-z0-9]+")
_BUY_AFTER_RE = re.compile(
    r"^\s*(?:点击|确认|解锁)?购买(?:查看|数据)?\s*(?::|(?P<opening>\())?\s*(?P<price>[1-9][0-9]{0,2})\s*积分\s*(?(opening)\))\s*$"
)
_BUY_BEFORE_RE = re.compile(
    r"^\s*(?:花费|消耗|支付)?\s*(?P<price>[1-9][0-9]{0,2})\s*积分\s*(?:点击|确认|解锁)?购买(?:查看|数据)?\s*$"
)


def _is_url_button(btn) -> bool:
    raw = getattr(btn, "button", None)
    return raw is not None and hasattr(raw, "url") and not hasattr(raw, "data")


def approved_price(msg) -> int | None:
    labels = [
        getattr(b, "text", "") or ""
        for row in (getattr(msg, "buttons", None) or [])
        for b in row
        if not _is_url_button(b) and "购买" in (getattr(b, "text", "") or "")
    ]
    if len(labels) != 1:
        return None
    normalized = labels[0].translate(str.maketrans("（）：", "():"))
    cleaned = _BUY_PREFIX_STRIP_RE.sub("", normalized).strip()
    match = _BUY_AFTER_RE.fullmatch(cleaned) or _BUY_BEFORE_RE.fullmatch(cleaned)
    if not match:
        return None
    price = int(match["price"])
    if 1 <= price <= JR_MAX_BUY_PRICE:
        return price
    return None


def find_buy_button(msg) -> tuple[int, int, str] | None:
    generic = None
    for r, row in enumerate(getattr(msg, "buttons", None) or []):
        for c, btn in enumerate(row):
            if _is_url_button(btn):
                continue
            label = getattr(btn, "text", "") or ""
            if "购买" in label:
                generic = generic or (r, c, label)
                if any(1 <= int(n) <= JR_MAX_BUY_PRICE for n in re.findall(r"\d+", label)):
                    return r, c, label
    return generic


def find_next_page_button(msg) -> tuple[int, int, str] | None:
    for r, row in enumerate(getattr(msg, "buttons", None) or []):
        for c, btn in enumerate(row):
            if (getattr(btn, "text", "") or "") == "下一页":
                return r, c, "下一页"
    return find_button(msg, JR_NEXT_PAGE_KEYWORDS)


def is_verification_message(msg) -> bool:
    text = getattr(msg, "text", "") or ""
    if "验证通过" in text:
        return False
    if (
        parse_header(msg)
        or find_buy_button(msg)
        or find_next_page_button(msg)
        or find_button(msg, JR_EXPORT_KEYWORDS)
    ):
        return False
    if any(k in text for k in JR_VERIFY_KEYWORDS):
        return True
    return bool(getattr(msg, "media", None) and getattr(msg, "buttons", None))


def parse_page_info(msg) -> tuple[int, int] | None:
    hdr = parse_header(msg)
    if hdr and hdr[1] is not None and hdr[2] is not None:
        return hdr[1], hdr[2]
    m = _PAGE_LINE_RE.fullmatch(unicodedata.normalize("NFKC", _first_line(msg)))
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def clean_page_text(msg) -> str:
    lines = (getattr(msg, "text", "") or "").strip().splitlines()
    if not lines:
        return ""
    hdr = parse_header(msg)
    if hdr:
        lines[0] = f"🔍共{hdr[0]}条信息"
    elif _PAGE_LINE_RE.fullmatch(unicodedata.normalize("NFKC", lines[0])):
        lines.pop(0)
    return "\n".join(lines).strip()


def normalize_full_text(text: str) -> str:
    lines: list[str] = []
    seen_header = False
    prev_blank = False
    for raw in (text or "").replace("`", "").splitlines():
        line = raw.rstrip()
        m = JR_HEADER_RE.fullmatch(unicodedata.normalize("NFKC", line.strip()))
        if m:
            if seen_header:
                continue
            seen_header = True
            line = f"🔍共{int(m.group(1))}条信息"
        if not line.strip():
            if lines and not prev_blank:
                lines.append("")
            prev_blank = True
            continue
        lines.append(line)
        prev_blank = False
    return "\n".join(lines).strip()


def _has_functional_buttons(msg) -> bool:
    return bool(
        find_buy_button(msg)
        or find_next_page_button(msg)
        or find_button(msg, JR_EXPORT_KEYWORDS)
    )


def _entity_languages(msg) -> list[str]:
    langs: list[str] = []
    for ent in getattr(msg, "entities", None) or []:
        lang = getattr(ent, "language", None)
        if isinstance(lang, str) and lang.strip():
            langs.append(lang.strip())
    return langs


def _strip_code_fence(text: str) -> str:
    stripped = (text or "").strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def classify_message(msg) -> str:
    if parse_cooldown_seconds(msg) is not None:
        return "cooldown"
    if is_verification_message(msg):
        return "manual"
    if is_pending_message(msg):
        return "pending"
    if getattr(msg, "document", None):
        return "result"
    text = getattr(msg, "text", "") or ""
    if any(k in text for k in JR_BANNED_KEYWORDS):
        return "banned"
    if any(k in text for k in ("积分不足", "余额不足", "查询失败")):
        return "failed"
    if (
        find_buy_button(msg)
        or parse_page_info(msg)
        or find_next_page_button(msg)
        or find_button(msg, JR_EXPORT_KEYWORDS)
        or parse_header(msg)
    ):
        return "result"
    raw_text = getattr(msg, "raw_text", None) or ""
    candidates = [text, raw_text, *_entity_languages(msg)]
    empty_keywords = ("未找到相关信息", "未查询到", "未找到", "无查询结果")
    if any(k in item for item in candidates for k in empty_keywords):
        return "empty"
    return "unknown"


def _match_kv_lines(text: str, labels: tuple[str, ...], first_expected: str) -> bool:
    lines = [ln for ln in _strip_code_fence(text).splitlines() if ln.strip()]
    if len(lines) != len(labels):
        return False
    for idx, (expected, line) in enumerate(zip(labels, lines)):
        name, sep, val = line.replace("：", ":").partition(":")
        if not sep or name.strip() != expected or ":" in val:
            return False
        if idx == 0 and val.strip().upper() != first_expected:
            return False
    return True


def is_basic_info_only(msg, query: str) -> bool:
    """识别巨人仅返回身份证基础信息或手机号归属地信息（允许存在广告跳转 URL 按钮）。"""
    if any(getattr(msg, attr, None) for attr in ("media", "document", "file")) or _has_functional_buttons(msg):
        return False
    text = getattr(msg, "raw_text", None) or getattr(msg, "text", "") or ""
    q = query.strip().upper()
    if re.fullmatch(r"[0-9]{17}[0-9X]", q):
        return _match_kv_lines(text, ("证件", "出生", "性别", "生日", "年龄", "生肖"), q)
    if re.fullmatch(r"1[3-9][0-9]{9}", q):
        return _match_kv_lines(text, ("手机号", "归属地", "运营商"), q)
    return False


def safe_filename(msg, default_prefix: str = "巨人导出") -> str:
    raw = (getattr(getattr(msg, "file", None), "name", "") or "").strip()
    raw = re.split(r"[\\/]", raw)[-1].strip()
    cleaned = re.sub(r"[\x00-\x1f]", "_", raw)
    return cleaned or f"{default_prefix}_{msg.id}.txt"


# ---------------- 巨人查询主服务 ----------------

class JRService:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        pool: UserbotPool,
        balances: BalanceService,
        ocr: OCRService,
    ):
        self.cfg = cfg
        self.db = db
        self.pool = pool
        self.balances = balances
        self.ocr = ocr
        self._query_locks = KeyedLocks()
        self.preverify_lock = asyncio.Lock()

    async def _save_text_file(self, text: str) -> Path:
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        out_dir = self.cfg.cache_dir / uuid.uuid4().hex
        out_dir.mkdir(parents=True, exist_ok=False)
        path = out_dir / "result.txt"
        await asyncio.to_thread(path.write_bytes, text.encode("utf-8"))
        return path

    async def _download_document(self, client, message) -> tuple[Path, str]:
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        out_dir = self.cfg.cache_dir / uuid.uuid4().hex
        out_dir.mkdir(parents=True, exist_ok=False)
        target = out_dir / "result.bin"
        name = safe_filename(message)
        async with self.pool.rpc_slot():
            downloaded = await asyncio.wait_for(
                client.download_media(message, file=str(target)),
                self.cfg.export_timeout,
            )
        actual = Path(downloaded or target).resolve()
        if actual != target.resolve() or not actual.is_file():
            raise FileNotFoundError("下载结果文件失败")
        return actual, name

    async def _pick_account(
        self, on_progress: ProgressCallback | None, *, exclude_phones: set[str] | None = None
    ) -> tuple[Account | None, str, bool]:
        """按积分降序选号；返回 (account, error_reason, fatal_batch)。"""
        deadline = time.monotonic() + ACCOUNT_WAIT_TIMEOUT
        while True:
            if self.pool.any_flood_active():
                return None, "存在账号触发电报限流，已暂停巨人调度，请稍后再试。", True

            accounts = tuple(self.pool.accounts.values())
            if not accounts:
                return None, "尚未登录任何协议号，请先使用 /login 登录。", True

            meta_map = await self.db.all_account_meta()
            usage_map = await self.db.all_jr_daily_usage()
            now = time.time()
            candidates: list[Account] = []
            earliest_retry = 0.0
            reasons: set[str] = set()

            for acc in accounts:
                if exclude_phones and acc.phone in exclude_phones:
                    reasons.add("积分不足")
                    continue
                if acc.state != AccountState.ONLINE:
                    reasons.add("离线/未授权")
                    continue
                meta = meta_map.get(acc.phone, {})
                if meta.get("jr_banned"):
                    reasons.add("巨人已封禁")
                    continue
                membership = meta.get("jr_membership", "unknown")
                if membership != "member":
                    used = usage_map.get(acc.phone, 0)
                    if used >= JR_FREE_DAILY_LIMIT:
                        reasons.add("免费号今日额度已满")
                        continue
                cd = meta.get("jr_cooldown_until", 0.0)
                if cd > now:
                    earliest_retry = min(earliest_retry, cd) if earliest_retry else cd
                    reasons.add("冷却中")
                    continue
                if acc.lock.locked():
                    retry = now + 1.5
                    earliest_retry = min(earliest_retry, retry) if earliest_retry else retry
                    reasons.add("忙碌中")
                    continue
                candidates.append(acc)

            if candidates:
                # 仅剩 1 个可用候选号时无需先发 /balance 排序，减少多余机器指令与耗时
                if len(candidates) == 1:
                    return candidates[0], "", False
                bal_results = await asyncio.gather(
                    *(self.balances.query(acc, JR, use_cache=True) for acc in candidates)
                )
                if any(r.rate_limited for r in bal_results):
                    return None, "查询积分时触发电报限流，已停止调度。", True
                today = beijing_date(now)
                ranked = sorted(
                    ((acc, r.value) for acc, r in zip(candidates, bal_results) if r.ok and r.value is not None),
                    key=lambda item: (
                        0 if meta_map.get(item[0].phone, {}).get("jr_membership") == "member" else 1,
                        0 if meta_map.get(item[0].phone, {}).get("jr_preverify_date") == today else 1,
                        -item[1],
                    ),
                )
                if ranked:
                    return ranked[0][0], "", False
                reasons.add("积分查询失败")

            if earliest_retry and time.monotonic() < deadline:
                wait_s = max(1.0, min(earliest_retry - time.time(), deadline - time.monotonic(), 30.0))
                if on_progress:
                    await on_progress(f"⏳ 协议号暂忙或冷却中，约 {math.ceil(wait_s)} 秒后自动重试选号…")
                await asyncio.sleep(wait_s)
                continue

            detail = "、".join(sorted(reasons)) or "无可用账号"
            fatal = not earliest_retry  # 并非临时等待超时，而是确实全部无额度或离线
            return None, f"暂无可用协议号（{detail}）。", fatal

    async def _resubmit_after_verify(self, client, account: Account, original_query: str):
        await self.db.set_jr_preverify_date(account.phone)
        meta = await self.db.get_account_meta(account.phone)
        if meta["jr_membership"] != "member":
            await self.db.set_jr_cooldown(account.phone, time.time() + JR_FREE_COOLDOWN_SECONDS)
        async with self.pool.rpc_slot():
            sent = await asyncio.wait_for(
                client.send_message(JR.username, original_query), self.cfg.reply_timeout
            )
        query_timeout = self.cfg.jr_query_timeout or self.cfg.reply_timeout
        reply = await wait_reply(
            client,
            JR.username,
            sent.id,
            lambda m: not is_pending_message(m),
            query_timeout,
            rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
        )
        return reply, sent.id

    async def _human_captcha_pause(self, started_mono: float) -> None:
        """模拟真人看图耗时再点击验证码按钮，避免 0.1s 级秒点触发上游风控。"""
        lo = float(getattr(self.cfg, "jr_captcha_delay_min", 2.0))
        hi = float(getattr(self.cfg, "jr_captcha_delay_max", 4.5))
        if hi < lo:
            hi = lo
        if hi <= 0:
            return
        target = random.uniform(lo, hi)
        remain = target - (time.monotonic() - started_mono)
        if remain > 0:
            await asyncio.sleep(remain)

    async def _solve_verification(
        self, client, account: Account, current_msg, original_query: str, on_progress: ProgressCallback | None
    ):
        """全自动解巨人验证：OCR 出答案点答案、读不出随机点一个换新图，最多 OCR_MAX_ATTEMPTS 轮。

        点错/瞎点都会让巨人删旧图发新图，所以无需人工兜底；连续 N 轮未通过即放弃本轮查询。
        """
        msg = current_msg

        for attempt in range(1, OCR_MAX_ATTEMPTS + 1):
            cands = extract_captcha_candidates(msg, only_callback=True)
            if not cands or not getattr(msg, "media", None):
                break
            attempt_started = time.monotonic()
            try:
                async with self.pool.rpc_slot():
                    img_bytes = await asyncio.wait_for(
                        client.download_media(msg, file=bytes), self.cfg.reply_timeout
                    )
                if not isinstance(img_bytes, bytes) or not img_bytes:
                    break
                try:
                    btn_idx, _, _ = await self.ocr.recognize_captcha(
                        img_bytes, [c.normalized for c in cands]
                    )
                    chosen = cands[btn_idx]
                except OCRError as exc:
                    # OCR 读不出：随便点一个按钮，赌换新图（有 1/len(cands) 概率直接蒙对）
                    log.info("自动 OCR 未识别 attempt=%d code=%s，随机点选换新图", attempt, exc.code)
                    if on_progress:
                        await on_progress(
                            f"🔐 第 {attempt}/{OCR_MAX_ATTEMPTS} 次识别未通过，随机点选换新图重试…"
                        )
                    chosen = random.choice(cands)
                await self._human_captcha_pause(attempt_started)
                old_sig = msg_signature(msg)
                async with self.pool.rpc_slot():
                    cb = await asyncio.wait_for(msg.click(chosen.row, chosen.col), self.cfg.reply_timeout)
                passed = "验证通过" in (getattr(cb, "message", "") or "")
                reply = None
                if not passed:
                    reply = await wait_reply(
                        client,
                        JR.username,
                        msg.id,
                        lambda m: not is_pending_message(m),
                        self.cfg.reply_timeout,
                        original=msg,
                        old_sig=old_sig,
                        rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
                    )
                    passed = bool(reply and "验证通过" in (getattr(reply, "text", "") or ""))
                if passed:
                    return await self._resubmit_after_verify(client, account, original_query)
                if reply is None:
                    break
                if classify_message(reply) == "manual":
                    msg = reply
                    continue
                return reply, msg.id
            except TimeoutError:
                raise
            except Exception as exc:
                log.warning("自动验证过程异常 attempt=%d", attempt, exc_info=exc)
                break

        return None, msg.id

    async def _try_export(
        self, client, account: Account, meta: dict, reply_msg, after_id: int
    ) -> tuple[JRResult | None, str]:
        """优先尝试导出文件，并识别会员/免费身份；24 小时内已知 free 的账号直接跳过按钮点击。"""
        member_epoch = int(meta.get("jr_membership_epoch") or 0)
        if getattr(reply_msg, "document", None):
            path, name = await self._download_document(client, reply_msg)
            saved = await self.db.set_jr_membership(
                account.phone, "member", expected_epoch=member_epoch
            )
            return JRResult(ok=True, kind="file", file_path=str(path), file_name=name), (
                "member" if saved else "unknown"
            )

        # 已确认为 free 且距离上次检测未满 24 小时，直接跳过导出按钮点击，省时防频控
        checked_at = float(meta.get("jr_membership_checked_at") or 0.0)
        if meta.get("jr_membership") == "free" and (time.time() - checked_at) < MEMBERSHIP_RECHECK_INTERVAL:
            return None, "free"

        btn = find_button(reply_msg, JR_EXPORT_KEYWORDS)
        if not btn:
            return None, "unknown"

        r, c, _ = btn
        async with self.pool.rpc_slot():
            before = await asyncio.wait_for(
                client.get_messages(JR.username, limit=1), self.cfg.reply_timeout
            )
            baseline = max([reply_msg.id, after_id, *(m.id for m in before)])
            cb = await asyncio.wait_for(reply_msg.click(r, c), self.cfg.reply_timeout)

        feedback = getattr(cb, "message", "") or ""
        if any(k in feedback for k in JR_FREE_EXPORT_KEYWORDS):
            saved = await self.db.set_jr_membership(
                account.phone, "free", expected_epoch=member_epoch
            )
            return None, "free" if saved else "unknown"

        def _export_reply(m) -> bool:
            text = getattr(m, "text", "") or ""
            if any(k in text for k in JR_FREE_EXPORT_KEYWORDS):
                return True
            return bool(getattr(m, "document", None) or (getattr(m, "file", None) and getattr(m, "media", None)))

        cand = await wait_reply(
            client,
            JR.username,
            baseline,
            _export_reply,
            self.cfg.export_timeout,
            rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
        )
        if cand is None:
            return None, "unknown"
        if any(k in (getattr(cand, "text", "") or "") for k in JR_FREE_EXPORT_KEYWORDS):
            saved = await self.db.set_jr_membership(
                account.phone, "free", expected_epoch=member_epoch
            )
            return None, "free" if saved else "unknown"

        try:
            path, name = await self._download_document(client, cand)
            saved = await self.db.set_jr_membership(
                account.phone, "member", expected_epoch=member_epoch
            )
            return JRResult(ok=True, kind="file", file_path=str(path), file_name=name), (
                "member" if saved else "unknown"
            )
        except Exception as exc:
            log.warning("导出文件下载失败，降级本地翻页", exc_info=exc)
            return None, "member"

    async def _collect_pages(
        self, client, first_msg, on_progress: ProgressCallback | None
    ) -> tuple[str, int, int | None, bool, bool]:
        """本地翻页收集（最多 200 页），返回 (merged_text, page_count, total_pages, is_paginated, incomplete)。"""
        pages: list[str] = []
        try:
            return await self._read_pages(client, first_msg, on_progress, pages)
        except asyncio.CancelledError:
            if pages:
                raise PagesCancelled(pages) from None
            raise

    async def _read_pages(self, client, first_msg, on_progress, pages):
        seen_sigs: set[tuple] = set()
        current = first_msg
        first_info = parse_page_info(first_msg)
        expected_total: int | None = first_info[1] if first_info else None
        paginated = bool((first_info and first_info[1] > 1) or find_next_page_button(first_msg))
        incomplete = False
        last_page_num = 0
        started = time.monotonic()

        for page_idx in range(1, JR_MAX_PAGES + 1):
            info = parse_page_info(current)
            if info:
                if expected_total is None:
                    expected_total = info[1]
                if info[0] <= last_page_num:
                    incomplete = True
                    break
                last_page_num = info[0]

            sig = (info, clean_page_text(current))
            if sig in seen_sigs:
                incomplete = True
                break
            seen_sigs.add(sig)
            pages.append(sig[1])

            if on_progress and paginated:
                if info:
                    elapsed = time.monotonic() - started
                    status = f"📄 第 {info[0]}/{info[1]} 页 · 已用 {int(elapsed)} 秒"
                    if page_idx >= 3 and info[1] > info[0]:
                        eta = math.ceil(elapsed * (info[1] - info[0]) / (page_idx - 1))
                        status += f" · 预计剩余 {eta} 秒"
                    await on_progress(status)
                else:
                    await on_progress(f"📄 正在收集结果：第 {page_idx} 页…")

            if info and info[0] >= info[1]:
                break
            nxt = find_next_page_button(current)
            if not nxt:
                if expected_total is not None and len(pages) < expected_total:
                    incomplete = True
                break
            if page_idx == JR_MAX_PAGES:
                incomplete = True
                break

            r, c, _ = nxt
            old_sig = msg_signature(current)
            try:
                async with self.pool.rpc_slot():
                    await asyncio.wait_for(current.click(r, c), self.cfg.reply_timeout)
                changed = await wait_reply(
                    client,
                    JR.username,
                    current.id,
                    lambda m: not is_pending_message(m),
                    JR_PAGE_TIMEOUT,
                    original=current,
                    old_sig=old_sig,
                    rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
                )
            except TimeoutError:
                changed = None

            if changed is None or classify_message(changed) != "result":
                incomplete = True
                break
            current = changed
            await asyncio.sleep(JR_PAGE_INTERVAL)

        if expected_total is not None and len(pages) < expected_total:
            incomplete = True

        merged = normalize_full_text("\n\n".join(p for p in pages if p))
        return merged, len(pages), expected_total, paginated, incomplete

    async def query(
        self,
        text: str,
        *,
        on_progress: ProgressCallback | None = None,
        request_id: str | None = None,
    ) -> JRResult:
        trace = QueryTrace(
            kind="jr",
            query_hash=query_fingerprint(text),
            request_id=normalize_request_id(request_id),
        )
        try:
            res = await self._query_impl(text, on_progress=on_progress, trace=trace)
        except asyncio.CancelledError:
            trace.error = "cancelled"
            finish_trace(trace, JRResult(ok=False, kind="error", reason="已取消"))
            raise
        except Exception as exc:
            trace.error = f"exception:{type(exc).__name__}"
            finish_trace(trace, JRResult(ok=False, kind="error", reason="查询异常"))
            raise
        finish_trace(trace, res)
        return res

    async def _query_impl(
        self,
        text: str,
        *,
        on_progress: ProgressCallback | None = None,
        trace: QueryTrace,
    ) -> JRResult:
        text = (text or "").strip()
        if not text:
            trace.error = "empty_query"
            return JRResult(ok=False, kind="error", reason="查询内容不能为空。")

        cache_key = make_cache_key("jr", text)
        async with self._query_locks.hold(cache_key):
            # 1. 查缓存
            cached = await self.db.get_cache(cache_key)
            if cached is not None:
                if cached.result_type == "file":
                    if cached.file_path and Path(cached.file_path).is_file():
                        trace.cache_hit = True
                        trace.path = "cache"
                        return JRResult(
                            ok=True,
                            kind="file",
                            file_path=cached.file_path,
                            file_name=cached.file_name or "巨人查询结果.txt",
                            from_cache=True,
                        )
                elif cached.text == EMPTY_CACHE_SENTINEL:
                    trace.cache_hit = True
                    trace.path = "cache"
                    return JRResult(ok=True, kind="empty", text="查询空", from_cache=True)
                elif cached.text:
                    trace.cache_hit = True
                    trace.path = "cache"
                    return JRResult(ok=True, kind="text", text=cached.text, from_cache=True)

            # 2. 选号并执行（有界换号重试，避免死循环）
            max_attempts = max(len(self.pool.accounts) * 2, 5)
            excluded_phones: set[str] = set()
            for _ in range(max_attempts):
                if on_progress:
                    await on_progress("🔎 正在选择…")
                with trace.measure("pick"):
                    account, err, fatal = await self._pick_account(on_progress, exclude_phones=excluded_phones)
                if account is None:
                    trace.error = "no_account"
                    return JRResult(ok=False, kind="error", reason=err, fatal_batch=fatal)

                try:
                    async with self.pool.hold_account(account, wait=False) as client:
                        meta = await self.db.get_account_meta(account.phone)
                        trace.attempts += 1
                        trace.account_tail = account.phone[-4:]
                        trace.membership = meta.get("jr_membership", "unknown")
                        is_member = meta.get("jr_membership") == "member"
                        claimed: int | None = None
                        cooldown_until: float | None = None
                        previous_cooldown = float(meta.get("jr_cooldown_until") or 0.0)
                        usage_day = ""
                        dispatch_started = False
                        quota_exhausted = False

                        if on_progress:
                            await on_progress(f"📤 正在向巨人提交查询（尾号 {account.phone[-4:]}）…")
                        async with self.pool.rpc_slot():
                            try:
                                if not is_member:
                                    # 占额与退款必须使用同一个北京时间日期；shield 防止外层取消留下未知的提交结果。
                                    usage_day = beijing_date()
                                    claim_task = asyncio.create_task(
                                        self.db.claim_jr_daily_usage(
                                            account.phone, JR_FREE_DAILY_LIMIT, day=usage_day
                                        )
                                    )
                                    claimed, claim_cancelled = await _settle_shielded_task(claim_task)
                                    if claim_cancelled:
                                        raise asyncio.CancelledError
                                    if claimed is None:
                                        quota_exhausted = True
                                    else:
                                        cooldown_until = time.time() + JR_FREE_COOLDOWN_SECONDS
                                        await self.db.set_jr_cooldown(account.phone, cooldown_until)
                                if not quota_exhausted:
                                    dispatch_started = False
                                    dispatch_started = True
                                    sent = await asyncio.wait_for(
                                        client.send_message(JR.username, text), self.cfg.reply_timeout
                                    )
                            except BaseException:
                                cancel_during_refund = False
                                if claimed is not None and not dispatch_started:
                                    try:
                                        cancel_during_refund = await _refund_jr_claim(
                                            self.db,
                                            account.phone,
                                            usage_day,
                                            cooldown_token=cooldown_until,
                                            restore_cooldown=previous_cooldown,
                                        )
                                    except Exception as exc:
                                        log.error(
                                            "退还JR每日额度异常 phone_tail=%s error_type=%s",
                                            account.phone[-4:],
                                            type(exc).__name__,
                                        )
                                if cancel_during_refund:
                                    raise asyncio.CancelledError
                                raise
                        if quota_exhausted:
                            excluded_phones.add(account.phone)
                            if on_progress:
                                await on_progress(
                                    f"⚠️ 尾号 {account.phone[-4:]} 今日免费额度已满，自动切换其他账号…"
                                )
                            continue
                        after_id = sent.id
                        query_timeout = self.cfg.jr_query_timeout or self.cfg.reply_timeout
                        with trace.measure("wait"):
                            reply = await wait_reply(
                                client,
                                JR.username,
                                after_id,
                                lambda m: not is_pending_message(m),
                                query_timeout,
                                rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
                            )

                        if reply is None:
                            trace.error = "wait_reply_timeout"
                            return JRResult(ok=False, kind="error", reason="等待巨人回复超时，请稍后再试。")

                        kind = classify_message(reply)
                        if kind == "manual":
                            trace.path = "verification"
                            if on_progress:
                                await on_progress("🔐 遇到安全验证，正在自动识别…")
                            try:
                                reply, after_id = await self._solve_verification(
                                    client, account, reply, text, on_progress
                                )
                            except TimeoutError:
                                trace.error = "verification_timeout"
                                return JRResult(ok=False, kind="error", reason="安全验证超时，本次查询已取消。")
                            if reply is None:
                                if any(
                                    p != account.phone
                                    and p not in excluded_phones
                                    and a.state == AccountState.ONLINE
                                    for p, a in self.pool.accounts.items()
                                ):
                                    excluded_phones.add(account.phone)
                                    if on_progress:
                                        await on_progress(
                                            f"⚠️ 尾号 {account.phone[-4:]} 安全验证未通过，自动切换其他协议号…"
                                        )
                                    continue
                                trace.error = "verification_failed"
                                return JRResult(ok=False, kind="error", reason="安全验证未通过或已取消，请稍后重试。")
                            kind = classify_message(reply)
                            if kind == "manual":
                                if any(
                                    p != account.phone
                                    and p not in excluded_phones
                                    and a.state == AccountState.ONLINE
                                    for p, a in self.pool.accounts.items()
                                ):
                                    excluded_phones.add(account.phone)
                                    if on_progress:
                                        await on_progress(
                                            f"⚠️ 尾号 {account.phone[-4:]} 安全验证多次未通过，自动切换其他协议号…"
                                        )
                                    continue
                                trace.error = "verification_rejected"
                                return JRResult(ok=False, kind="error", reason="安全验证多次未通过，本次查询已取消。")

                        if kind == "cooldown":
                            cd_sec = parse_cooldown_seconds(reply) or JR_FREE_COOLDOWN_SECONDS
                            await self.db.set_jr_cooldown(
                                account.phone, time.time() + cd_sec, force_free=True
                            )
                            if on_progress:
                                await on_progress(f"⏳ 尾号 {account.phone[-4:]} 触发频率限制({cd_sec}s)，自动切换其他账号…")
                            continue

                        if kind == "banned":
                            await self.db.set_jr_banned(account.phone, True)
                            self.balances.invalidate(account.phone, JR.key)
                            excluded_phones.add(account.phone)
                            log.warning("协议号已被巨人封禁，已自动隔离 phone_tail=%s", account.phone[-4:])
                            if on_progress:
                                await on_progress(
                                    f"🚫 尾号 {account.phone[-4:]} 已被巨人封禁，已自动隔离并切换其他协议号…"
                                )
                            continue

                        if kind == "failed":
                            reply_text = getattr(reply, "text", "") or ""
                            if "积分不足" in reply_text or "余额不足" in reply_text:
                                if hasattr(self.balances, "set_cached"):
                                    self.balances.set_cached(account.phone, JR.key, 0)
                                else:
                                    self.balances.invalidate(account.phone, JR.key)
                                excluded_phones.add(account.phone)
                                if on_progress:
                                    await on_progress(f"⚠️ 尾号 {account.phone[-4:]} 积分不足，自动切换其他协议号…")
                                continue
                            self.balances.invalidate(account.phone, JR.key)
                            trace.path = "upstream"
                            trace.error = "query_failed"
                            return JRResult(ok=False, kind="error", reason="巨人返回查询失败或积分不足。")

                        if kind == "empty" or (kind != "result" and is_basic_info_only(reply, text)):
                            await self.db.set_cache(
                                cache_key,
                                CachedResult("text", text=EMPTY_CACHE_SENTINEL),
                                min(60, self.cfg.result_cache_ttl),
                            )
                            trace.path = "empty"
                            return JRResult(ok=True, kind="empty", text="查询空")

                        if kind != "result":
                            trace.path = "upstream"
                            log.info("jr_unknown request_id=%s rows=%d document=%s media=%s",
                                     trace.request_id, len(getattr(reply, "buttons", None) or []),
                                     bool(getattr(reply, "document", None)), bool(getattr(reply, "media", None)))
                            trace.error = "unrecognized_reply"
                            return JRResult(ok=False, kind="error", reason="无法识别巨人回复内容，请稍后重试。")

                        # 3. 付费购买确认
                        buy = find_buy_button(reply)
                        if buy:
                            price = approved_price(reply)
                            if price is None:
                                trace.error = "price_blocked"
                                btn_labels = [
                                    getattr(b, "text", "") or ""
                                    for row in (getattr(reply, "buttons", None) or [])
                                    for b in row
                                    if "购买" in (getattr(b, "text", "") or "")
                                ]
                                log.warning(
                                    "jr_price_blocked request_id=%s buy_buttons=%r",
                                    trace.request_id,
                                    btn_labels,
                                )
                                return JRResult(ok=False, kind="error", reason="购买金额不明确或超出允许档位，未点击购买。")
                            if on_progress:
                                await on_progress(f"💳 正在确认购买（{price} 积分）…")
                            old_sig = msg_signature(reply)
                            self.balances.invalidate(account.phone, JR.key)
                            trace.path = "purchase"
                            async with self.pool.rpc_slot():
                                await asyncio.wait_for(reply.click(buy[0], buy[1]), self.cfg.reply_timeout)
                            reply = await wait_reply(
                                client,
                                JR.username,
                                reply.id,
                                lambda m: not is_pending_message(m),
                                JR_PAGE_TIMEOUT,
                                original=reply,
                                old_sig=old_sig,
                                rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
                            )
                            if reply is None or classify_message(reply) != "result" or find_buy_button(reply):
                                trace.path = "purchase"
                                trace.error = "purchase_unconfirmed"
                                return JRResult(ok=False, kind="error", reason="购买后未收到确认结果，请核对上游记录。", fatal_batch=True)

                        # 4. 优先尝试「导出数据」，失败或已知免费号无缝降级本地翻页
                        if on_progress:
                            await on_progress("📥 正在获取完整结果…")
                        trace.path = "upstream_document" if getattr(reply, "document", None) else "export"
                        with trace.measure("export"):
                            exported, export_state = await self._try_export(client, account, meta, reply, after_id)
                        trace.export = export_state
                        if export_state in ("member", "free"):
                            trace.membership = export_state
                        if exported is not None:
                            self.balances.invalidate(account.phone, JR.key)
                            await self.db.set_cache(
                                cache_key,
                                CachedResult("file", file_path=exported.file_path, file_name=exported.file_name),
                                self.cfg.result_cache_ttl,
                            )
                            return exported

                        with trace.measure("pages"):
                            merged, page_count, total_pages, paginated, incomplete = await self._collect_pages(
                                client, reply, on_progress
                            )
                        trace.path = "pages"
                        trace.pages = page_count
                        trace.total_pages = total_pages
                        trace.incomplete = incomplete
                        if not merged:
                            trace.error = "empty_pages"
                            return JRResult(ok=False, kind="error", reason="未收集到有效查询结果。")

                        self.balances.invalidate(account.phone, JR.key)

                        need_file = paginated or incomplete or utf16_len(merged) > 3500
                        if need_file:
                            fname = "巨人查询部分结果.txt" if incomplete else "巨人查询结果.txt"
                            if incomplete:
                                count_str = (
                                    f"已收集 {page_count}/{total_pages} 页"
                                    if total_pages is not None
                                    else f"已收集 {page_count} 页"
                                )
                                body = f"部分结果（翻页未完整，{count_str}）\n\n{merged}"
                            else:
                                body = merged
                            path = await self._save_text_file(body)
                            res = JRResult(
                                ok=True,
                                kind="file",
                                file_path=str(path),
                                file_name=fname,
                                partial=incomplete,
                            )
                            if not incomplete:
                                await self.db.set_cache(
                                    cache_key,
                                    CachedResult("file", file_path=str(path), file_name=fname),
                                    self.cfg.result_cache_ttl,
                                )
                            return res

                        await self.db.set_cache(
                            cache_key,
                            CachedResult("text", text=merged),
                            self.cfg.result_cache_ttl,
                        )
                        return JRResult(ok=True, kind="text", text=merged)

                except AccountUnavailable:
                    if trace.path == "purchase":
                        trace.error = "purchase_unconfirmed"
                        return JRResult(ok=False, kind="error", reason="购买状态未知，请先核对扣款。", fatal_batch=True)
                    continue
                except FloodWaitError as exc:
                    trace.error = "flood_wait"
                    return JRResult(
                        ok=False,
                        kind="error",
                        reason=f"触发电报限流，请等待 {exc.seconds} 秒后再试。",
                        fatal_batch=True,
                    )
                except Exception as exc:
                    trace.error = f"exception:{type(exc).__name__}"
                    if trace.path == "purchase":
                        return JRResult(ok=False, kind="error", reason="购买状态未知，请先核对扣款。", fatal_batch=True)
                    log.error("巨人查询异常", exc_info=exc)
                    return JRResult(ok=False, kind="error", reason=f"查询发生异常（{type(exc).__name__}）。")

            trace.error = "retry_exhausted"
            return JRResult(ok=False, kind="error", reason="多次尝试换号仍未成功，请稍后再试。")

    async def preverify_account(self, account: Account, *, force: bool = False) -> PreverifyResult:
        """对单个协议号执行纯自动 OCR 预过巨人安全验证（不弹私聊、通过即停手不重发查询）。"""
        today = beijing_date()
        meta = await self.db.get_account_meta(account.phone)
        if not force and meta.get("jr_banned"):
            return PreverifyResult("banned", "已被巨人封禁")
        if not force and meta.get("jr_membership") == "member":
            return PreverifyResult("skipped", "已确认会员免验")
        if not force and meta.get("jr_preverify_date") == today:
            return PreverifyResult("skipped", "今日已预验")
        if account.flood_until > time.time():
            return PreverifyResult("unavailable", "电报限流冷却中")
        if float(meta.get("jr_cooldown_until") or 0.0) > time.time():
            return PreverifyResult("cooldown", "巨人查询冷却中")
        if meta.get("jr_membership") == "free":
            usage = await self.db.all_jr_daily_usage(today)
            if usage.get(account.phone, 0) >= JR_FREE_DAILY_LIMIT:
                return PreverifyResult("skipped", "免费号今日额度已满，跳过预验")

        try:
            async with self.pool.hold_account(account, wait=False) as client:
                live_meta = await self.db.get_account_meta(account.phone)
                # 取得账号锁后刷新日期：锁内检查、占额和写预验日期必须属于同一北京时间日。
                today = beijing_date()
                if not force and live_meta.get("jr_banned"):
                    return PreverifyResult("banned", "已被巨人封禁")
                if not force and live_meta.get("jr_membership") == "member":
                    return PreverifyResult("skipped", "已确认会员免验")
                if not force and live_meta.get("jr_preverify_date") == today:
                    return PreverifyResult("skipped", "今日已预验")
                if float(live_meta.get("jr_cooldown_until") or 0.0) > time.time():
                    return PreverifyResult("cooldown", "巨人查询冷却中")
                is_member = live_meta.get("jr_membership") == "member"
                claimed: int | None = None
                cooldown_until: float | None = None
                previous_cooldown = float(live_meta.get("jr_cooldown_until") or 0.0)
                usage_day = ""
                dispatch_started = False
                quota_exhausted = False
                async with self.pool.rpc_slot():
                    # 真正派发前再取一次日期：等待 RPC 槽位也可能跨过北京时间午夜。
                    today = beijing_date()
                    try:
                        if not is_member:
                            usage_day = today
                            claim_task = asyncio.create_task(
                                self.db.claim_jr_daily_usage(
                                    account.phone, JR_FREE_DAILY_LIMIT, day=usage_day
                                )
                            )
                            claimed, claim_cancelled = await _settle_shielded_task(claim_task)
                            if claim_cancelled:
                                raise asyncio.CancelledError
                            if claimed is None:
                                quota_exhausted = True
                            else:
                                cooldown_until = time.time() + JR_FREE_COOLDOWN_SECONDS
                                await self.db.set_jr_cooldown(account.phone, cooldown_until)
                        if not quota_exhausted:
                            probe = generate_preverify_probe()
                            dispatch_started = False
                            dispatch_started = True
                            sent = await asyncio.wait_for(
                                client.send_message(JR.username, probe),
                                self.cfg.reply_timeout,
                            )
                    except BaseException:
                        cancel_during_refund = False
                        if claimed is not None and not dispatch_started:
                            try:
                                cancel_during_refund = await _refund_jr_claim(
                                    self.db,
                                    account.phone,
                                    usage_day,
                                    cooldown_token=cooldown_until,
                                    restore_cooldown=previous_cooldown,
                                )
                            except Exception as exc:
                                log.error(
                                    "退还未派发JR预验额度异常 phone_tail=%s error_type=%s",
                                    account.phone[-4:],
                                    type(exc).__name__,
                                )
                        if cancel_during_refund:
                            raise asyncio.CancelledError
                        raise
                if quota_exhausted:
                    return PreverifyResult("skipped", "免费号今日额度已满，跳过预验")
                reply = await wait_reply(
                    client,
                    JR.username,
                    sent.id,
                    lambda m: not is_pending_message(m),
                    self.cfg.reply_timeout,
                    rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
                )
                if reply is None:
                    return PreverifyResult("failed", "等待回复超时")

                cd = parse_cooldown_seconds(reply)
                if cd is not None:
                    await self.db.set_jr_cooldown(account.phone, time.time() + cd, force_free=True)
                    return PreverifyResult("cooldown", f"巨人冷却({cd}s)")

                kind = classify_message(reply)
                if kind == "banned":
                    await self.db.set_jr_banned(account.phone, True)
                    log.warning("巨人预验证检测到协议号已封禁，已自动隔离 phone_tail=%s", account.phone[-4:])
                    return PreverifyResult("banned", "账户已封禁（已自动隔离）")
                if kind in ("result", "empty") or (kind != "manual" and is_basic_info_only(reply, probe)):
                    if live_meta.get("jr_banned"):
                        await self.db.set_jr_banned(account.phone, False)
                    if not is_member:
                        await self.db.set_jr_cooldown(account.phone, time.time() + JR_FREE_COOLDOWN_SECONDS)
                    await self.db.set_jr_preverify_date(account.phone, today)
                    return PreverifyResult("already_ok", "当前免验")
                if kind != "manual":
                    return PreverifyResult("failed", "预验证返回异常回复")

                msg = reply
                for attempt in range(1, OCR_MAX_ATTEMPTS + 1):
                    cands = extract_captcha_candidates(msg, only_callback=True)
                    if not cands or not getattr(msg, "media", None):
                        return PreverifyResult("failed", "验证码按钮异常")
                    attempt_started = time.monotonic()
                    async with self.pool.rpc_slot():
                        img_bytes = await asyncio.wait_for(
                            client.download_media(msg, file=bytes), self.cfg.reply_timeout
                        )
                    if not isinstance(img_bytes, bytes) or not img_bytes:
                        return PreverifyResult("failed", "下载验证码失败")
                    try:
                        btn_idx, _, _ = await self.ocr.recognize_captcha(
                            img_bytes, [c.normalized for c in cands]
                        )
                        chosen = cands[btn_idx]
                    except OCRError as exc:
                        # OCR 读不出：随便点一个按钮，赌换新图（点错后巨人自动删旧图发新验证图）
                        log.info("预验证 OCR 未识别 attempt=%d code=%s，随机点选换新图", attempt, exc.code)
                        chosen = random.choice(cands)

                    await self._human_captcha_pause(attempt_started)
                    old_sig = msg_signature(msg)
                    async with self.pool.rpc_slot():
                        cb = await asyncio.wait_for(
                            msg.click(chosen.row, chosen.col), self.cfg.reply_timeout
                        )
                    passed = "验证通过" in (getattr(cb, "message", "") or "")
                    next_msg = None
                    if not passed:
                        next_msg = await wait_reply(
                            client,
                            JR.username,
                            msg.id,
                            lambda m: not is_pending_message(m),
                            self.cfg.reply_timeout,
                            original=msg,
                            old_sig=old_sig,
                            rpc_timeout=self.cfg.reply_timeout, rpc_slot=self.pool.rpc_slot,
                        )
                        passed = bool(next_msg and "验证通过" in (getattr(next_msg, "text", "") or ""))
                    if passed:
                        # 验证通过即止步，不重发探测词，避免白扣额度或积分
                        if live_meta.get("jr_banned"):
                            await self.db.set_jr_banned(account.phone, False)
                        if not is_member:
                            await self.db.set_jr_cooldown(account.phone, time.time() + JR_FREE_COOLDOWN_SECONDS)
                        await self.db.set_jr_preverify_date(account.phone, today)
                        return PreverifyResult("passed", "自动OCR通过")
                    if next_msg is not None and classify_message(next_msg) == "manual":
                        msg = next_msg
                        continue
                    return PreverifyResult("failed", f"第{attempt}轮验证未通过")

                return PreverifyResult("failed", "多次OCR未通过")
        except AccountUnavailable:
            return PreverifyResult("unavailable", "账号不可用或忙碌")
        except FloodWaitError as exc:
            return PreverifyResult("rate_limited", f"触发限流({exc.seconds}s)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("巨人预验证异常 phone_tail=%s", account.phone[-4:], exc_info=exc)
            return PreverifyResult("failed", f"异常({type(exc).__name__})")

    async def preverify_all(
        self,
        *,
        force: bool = False,
        on_progress: ProgressCallback | None = None,
        stagger: bool = False,
    ) -> list[tuple[str, PreverifyResult]]:
        """批量预过所有账号巨人安全验证。"""
        async with self.preverify_lock:
            accounts = tuple(self.pool.accounts.values())
            results: list[tuple[str, PreverifyResult]] = []
            for idx, acc in enumerate(accounts, 1):
                if self.pool.stopping:
                    break
                if on_progress:
                    await on_progress(f"🔐 正在预验证 [{idx}/{len(accounts)}] 尾号 {acc.phone[-4:]}…")
                res = await self.preverify_account(acc, force=force)
                results.append((acc.phone, res))
                if res.status == "rate_limited":
                    break
                if idx < len(accounts) and res.status not in ("skipped", "unavailable", "cooldown"):
                    delay = random.uniform(3.0, 10.0) if stagger else random.uniform(1.0, 2.0)
                    await asyncio.sleep(delay)
            return results

    async def preverify_loop(self) -> None:
        """每天北京时间 00:05~00:35 自动错峰预过巨人验证。"""
        while not self.pool.stopping:
            try:
                delay = seconds_until_next_preverify()
                log.info("巨人每日自动预验证已调度，约 %.1f 分钟后执行", delay / 60.0)
                await asyncio.sleep(delay)
                if self.pool.stopping:
                    break
                results = await self.preverify_all(force=False, stagger=True)
                passed = sum(1 for _, r in results if r.status == "passed")
                ok = sum(1 for _, r in results if r.status == "already_ok")
                banned = sum(1 for _, r in results if r.status == "banned")
                failed = sum(1 for _, r in results if r.status == "failed")
                log.info(
                    "巨人每日自动预验证完成：通过 %d，免验 %d，封禁 %d，失败 %d，总计 %d",
                    passed,
                    ok,
                    banned,
                    failed,
                    len(results),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("巨人每日自动预验证循环异常", exc_info=exc)
                await asyncio.sleep(300)
