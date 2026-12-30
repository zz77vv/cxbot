"""轮转日志与敏感信息脱敏（保留安全栈帧位置，便于线上排障）。"""
from __future__ import annotations

import logging
import re
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import Config

_REDACTED = "[REDACTED]"
_TOKEN_RE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}")
# 兼容 18 位和旧版 15 位身份证；仅数字边界用于容忍紧邻字母的标识，
# 同时避免从更长纯数字中截取子串。
_ID_CARD_RE = re.compile(
    r"(?<!\d)(?:"
    r"[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx]"
    r"|[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}"
    r")(?!\d)"
)
# 兜底识别 11 位大陆手机号（允许 +86/0086、括号、点/横线/多空格）及带 + 的国际号码。
# 边界禁止 ASCII 字母数字，避免把 hex 请求 ID/指纹中的数字段误判成手机号；
# 对 +86 前缀额外禁止前导 +，防止从字母后的 +86 中间截取。
_PHONE_RE = re.compile(
    r"(?<![\dA-Za-z+])(?:"
    r"(?:(?:\+|00)?86[\s.-]*)?(?:\(\s*)?1[3-9]\d(?:\s*\))?(?:[\s.-]*\d){8}"
    r"|\+\d{1,3}(?:[\s.-]?\d){7,14}"
    r")(?![\dA-Za-z])"
)
# Telegram Bot API URL：同时覆盖未知 token、token 的大小写百分号编码/双重编码，
# 以及整条 URL 被 quote/quote_plus 编码一层或两层的形式。
_ENCODED_URL_DELIMITER = (
    r"(?:%2[Ff]|%252[Ff]|%3[Ff]|%253[Ff]|%23|%2523|%20|%2520|%22|%2522|%27|%2527)"
)
_TELEGRAM_URL_RE = re.compile(
    r"(?i)(https?(?::|%3[Aa]|%253[Aa])"
    r"(?:/|%2[Ff]|%252[Ff]){2}"
    r"api\.telegram\.org"
    r"(?:/|%2[Ff]|%252[Ff])bot)"
    r"((?:(?!" + _ENCODED_URL_DELIMITER + r")[^\s/?#\"'<>])+)"
)
BEIJING_TZ = timezone(timedelta(hours=8))


def _percent_escape_pattern(value: str) -> str:
    """编译百分号转义串：仅转义的十六进制字母忽略大小写，其余字符精确保留。"""
    pieces: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == "%" and index + 2 < len(value) and all(
            char in "0123456789ABCDEFabcdef" for char in value[index + 1 : index + 3]
        ):
            digits = value[index + 1 : index + 3]
            pieces.append("%")
            for char in digits:
                pieces.append(f"[{char.lower()}{char.upper()}]" if char.isalpha() else char)
            index += 3
            # 双重编码中的第一层转义会变成 %25XX；XX 的十六进制大小写也应兼容。
            if digits == "25" and index + 2 <= len(value) and all(
                char in "0123456789ABCDEFabcdef" for char in value[index : index + 2]
            ):
                for char in value[index : index + 2]:
                    pieces.append(
                        f"[{char.lower()}{char.upper()}]" if char.isalpha() else char
                    )
                index += 2
            continue
        pieces.append(re.escape(value[index]))
        index += 1
    return "".join(pieces)


def _encoded_secret_patterns(secret: str) -> tuple[re.Pattern[str], ...]:
    """生成一层/两层 quote 与 quote_plus 变体（转义十六进制大小写不敏感）。"""
    encoded: set[str] = set()
    frontier = {secret}
    for _ in range(2):
        following: set[str] = set()
        for value in frontier:
            for candidate in (
                urllib.parse.quote(value, safe=""),
                urllib.parse.quote_plus(value),
            ):
                if candidate != value:
                    following.add(candidate)
        encoded.update(following)
        frontier = following
    encoded.discard(secret)
    return tuple(
        re.compile(_percent_escape_pattern(value))
        for value in sorted(encoded, key=len, reverse=True)
    )


def phone_tail(phone: object, width: int = 4) -> str:
    """返回仅供日志使用的号码尾段；业务层继续使用原始号码。"""
    value = str(phone or "").strip()
    if not value:
        return "-"
    return value[-width:] if width > 0 else "-"


def _describe_exception(exc_type, tb) -> str:
    frames = traceback.extract_tb(tb)
    location = ""
    if frames:
        last = frames[-1]
        location = f" at {Path(last.filename).name}:{last.lineno}({last.name})"
    return f"error_type={exc_type.__name__}{location}"


def exception_summary(exc: BaseException) -> str:
    """只输出异常类型和末帧位置，不把异常消息或完整栈带入日志。"""
    return _describe_exception(type(exc), exc.__traceback__)


class RedactionFilter(logging.Filter):
    def __init__(self, secrets: tuple[str, ...] = ()):
        super().__init__()
        self.secrets = tuple(dict.fromkeys(s for s in secrets if s))
        self._encoded_secret_patterns = tuple(
            pattern for secret in self.secrets for pattern in _encoded_secret_patterns(secret)
        )

    @staticmethod
    def _mask_phone(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return f"[PHONE:****{digits[-4:]}]"

    @staticmethod
    def _mask_id_card(match: re.Match[str]) -> str:
        value = match.group(0)
        return f"[ID:{value[:6]}{'*' * (len(value) - 10)}{value[-4:]}]"

    def _redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, _REDACTED)
        for pattern in self._encoded_secret_patterns:
            text = pattern.sub(_REDACTED, text)
        text = _TELEGRAM_URL_RE.sub(r"\1" + _REDACTED, text)
        text = _TOKEN_RE.sub(_REDACTED, text)
        text = _ID_CARD_RE.sub(self._mask_id_card, text)
        return _PHONE_RE.sub(self._mask_phone, text)

    def filter(self, record: logging.LogRecord) -> bool:
        message = self._redact(record.getMessage())
        if record.exc_info:
            if record.exc_info[0] is not None:
                exc_type, _, tb = record.exc_info
                message += f" {_describe_exception(exc_type, tb)}"
            record.exc_info = None
            record.exc_text = None
        elif record.exc_text:
            # 其它 handler 可能已缓存原始异常文本；清掉以免绕过本次脱敏。
            record.exc_text = None
        record.msg = message
        record.args = ()
        return True


# 兼容旧调用名；新代码统一使用 RedactionFilter。
SafeRedactFilter = RedactionFilter


def _attach_redaction_filter(handler: logging.Handler, redaction: RedactionFilter) -> None:
    """替换本模块此前挂载的过滤器，保留 handler 自己的过滤器，重复初始化不叠加。"""
    for old in list(handler.filters):
        if getattr(old, "_cxbot_managed_filter", False):
            handler.removeFilter(old)
    redaction._cxbot_managed_filter = True  # type: ignore[attr-defined]
    handler.addFilter(redaction)


class ReconnectFilter(logging.Filter):
    """Only coalesce the identical Telethon zero-retry error in the rotating file."""
    def __init__(self):
        super().__init__()
        self.last = None
        self.skipped = 0

    def filter(self, record):
        if (record.name != "telethon.network.mtprotosender"
                or record.getMessage() != "Automatic reconnection failed 0 time(s)"):
            return True
        now = time.monotonic()
        if self.last is not None and now - self.last < 30:
            self.skipped += 1
            return False
        if self.skipped:
            record.msg = record.getMessage() + f" suppressed={self.skipped}"
            record.args = ()
        self.last, self.skipped = now, 0
        return True


def setup_logging(cfg: Config) -> logging.Handler:
    cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        cfg.log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    redaction = RedactionFilter((cfg.bot_token, cfg.api_hash))
    _attach_redaction_filter(handler, redaction)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    # 日志格式没有时区后缀，统一强制北京时间，避免主机 TZ=UTC 时健康检查错位。
    formatter.converter = lambda seconds: datetime.fromtimestamp(seconds, BEIJING_TZ).timetuple()
    handler.addFilter(ReconnectFilter())
    handler.setFormatter(formatter)
    handler._cxbot_managed = True  # type: ignore[attr-defined]

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for old in list(root.handlers):
        if getattr(old, "_cxbot_managed", False):
            root.removeHandler(old)
            try:
                old.close()
            except Exception:
                pass
    root.addHandler(handler)
    # 中央脱敏覆盖 Root 上已存在的非托管 handler（如第三方默认控制台、测试捕获器），
    # 仅添加过滤器、不改动其格式/级别/关闭责任；此后新挂载的 handler 不在此范围。
    for existing in list(root.handlers):
        if existing is not handler and not getattr(existing, "_cxbot_managed", False):
            _attach_redaction_filter(existing, redaction)
    for noisy in ("httpx", "httpcore", "telethon"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handler
