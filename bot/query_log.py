"""查询链路结构化日志：只记录脱敏元数据，不写查询原文和结果正文。"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("bot.query")
_FINGERPRINT_KEY = secrets.token_bytes(32)
BEIJING_TZ = timezone(timedelta(hours=8))
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.:/+@-]+")
_REQUEST_ID_RE = re.compile(r"[0-9a-f]{12,32}")


def new_request_id() -> str:
    return uuid.uuid4().hex[:12]


def normalize_request_id(value: str | None) -> str:
    """只接受本地生成的十六进制 ID，防止外部输入污染 key=value 日志。"""
    raw = (value or "").strip().lower()
    return raw if _REQUEST_ID_RE.fullmatch(raw) else new_request_id()


def beijing_date(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, BEIJING_TZ).date().isoformat()


def _daily_fingerprint_key(day: str) -> bytes:
    label = b"cxbot-query-fingerprint:" + day.encode("ascii")
    return hmac.new(_FINGERPRINT_KEY, label, hashlib.sha256).digest()


def query_fingerprint(text: str) -> str:
    """按北京时间日界从进程内随机主密钥派生日密钥做 HMAC，仅用于同日关联，不能离线反查原文。"""
    normalized = re.sub(r"\s+", " ", (text or "").strip()).casefold()
    daily_key = _daily_fingerprint_key(beijing_date())
    return hmac.new(daily_key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _safe(value: Any) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return _SAFE_RE.sub("_", str(value))[:80].strip("_") or "-"


def result_bytes(result: Any) -> int:
    kind = getattr(result, "kind", "")
    path = getattr(result, "file_path", None)
    if kind == "file" and path:
        try:
            return Path(path).stat().st_size
        except OSError:
            return 0
    if kind != "text":
        return 0
    return len((getattr(result, "text", "") or "").encode("utf-8"))


@dataclass
class QueryTrace:
    kind: str
    query_hash: str = ""
    request_id: str = field(default_factory=new_request_id)
    started: float = field(default_factory=time.monotonic)
    cache_hit: bool = False
    account_tail: str = ""
    membership: str = ""
    path: str = ""
    export: str = ""
    pages: int = 0
    total_pages: int | None = None
    incomplete: bool = False
    attempts: int = 0
    error: str = ""
    finished: bool = False
    timings: dict[str, int] = field(default_factory=dict)

    @contextmanager
    def measure(self, stage: str):
        start = time.monotonic()
        try:
            yield
        finally:
            elapsed = int((time.monotonic() - start) * 1000)
            self.timings[stage] = self.timings.get(stage, 0) + elapsed


def finish_trace(trace: QueryTrace, result: Any) -> None:
    """输出一行 key=value 汇总日志（正常返回、错误、取消都调用）。"""
    if trace.finished:
        return
    trace.finished = True
    ok = bool(getattr(result, "ok", False))
    kind = getattr(result, "kind", "error") if ok else "error"
    size = result_bytes(result) if ok else 0
    duration_ms = max(0, int((time.monotonic() - trace.started) * 1000))
    log.info(
        "query_done kind=%s request_id=%s qhash=%s cache_hit=%s account_tail=%s "
        "membership=%s path=%s export=%s pages=%d total_pages=%s incomplete=%s "
        "attempts=%d result_kind=%s result_bytes=%d error=%s stages=%s duration_ms=%d",
        _safe(trace.kind),
        _safe(trace.request_id),
        _safe(trace.query_hash),
        _safe(trace.cache_hit),
        _safe(trace.account_tail),
        _safe(trace.membership),
        _safe(trace.path or ("-" if ok else "failed")),
        _safe(trace.export),
        trace.pages,
        _safe(trace.total_pages if trace.total_pages is not None else None),
        _safe(trace.incomplete),
        trace.attempts,
        _safe(kind),
        size,
        _safe(trace.error if not ok or trace.error else None),
        ",".join(f"{k}:{v}" for k, v in trace.timings.items()) or "-",
        duration_ms,
    )
