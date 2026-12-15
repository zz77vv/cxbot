"""查询链路日志与日志初始化的快速隔离测试。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import time
import urllib.parse
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import query_log
from bot.checkin import CheckinService
from bot.config import Config
from bot.logging_setup import RedactionFilter, setup_logging
from bot.query_log import (
    QueryTrace,
    finish_trace,
    new_request_id,
    normalize_request_id,
    query_fingerprint,
    result_bytes,
)
from bot.targets import TARGETS


def _cfg(tmp_path: Path) -> Config:
    return Config(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        admin_id=100,
        api_id=1,
        api_hash="0123456789abcdef0123456789abcdef",
        database=tmp_path / "data" / "bot.db",
        sessions_dir=tmp_path / "sessions",
        log_file=tmp_path / "logs" / "bot.log",
        cache_dir=tmp_path / "cache",
    )


@pytest.fixture
def isolated_logging_state():
    """保存并恢复根日志器及 setup_logging 会调整的第三方日志级别。"""
    root = logging.getLogger()
    noisy_names = ("httpx", "httpcore", "telethon")
    old_handlers = root.handlers[:]
    old_filters = {handler: list(handler.filters) for handler in old_handlers}
    old_root_level = root.level
    old_noisy_levels = {name: logging.getLogger(name).level for name in noisy_names}
    try:
        yield root
    finally:
        for handler in list(root.handlers):
            if handler not in old_handlers:
                root.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
        root.handlers[:] = old_handlers
        for handler, filters in old_filters.items():
            handler.filters[:] = filters
        root.setLevel(old_root_level)
        for name, level in old_noisy_levels.items():
            logging.getLogger(name).setLevel(level)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0123456789ab", "0123456789ab"),
        ("  AbCdEf012345 \t\r\n", "abcdef012345"),
        ("0123456789ABCDEF0123456789ABCDEF", "0123456789abcdef0123456789abcdef"),
    ],
)
def test_normalize_request_id_accepts_trimmed_lowercased_hex(value, expected, monkeypatch):
    def fail_if_fallback():
        raise AssertionError("合法 request_id 不应触发重新生成")

    monkeypatch.setattr(query_log, "new_request_id", fail_if_fallback)
    assert normalize_request_id(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "0123456789a",  # 11 位，过短
        "0" * 33,  # 33 位，过长
        "g123456789ab",
        "0123456789ab-extra",
        "01234567-89ab",
        "0123456789ab\nadmin=true",
        "0123456789ab extra",
        "０１２３４５６７８９ａｂ",
    ],
)
def test_normalize_request_id_replaces_invalid_input(value, monkeypatch):
    fallback = "000000000001"
    monkeypatch.setattr(query_log, "new_request_id", lambda: fallback)
    assert normalize_request_id(value) == fallback


def test_new_request_id_shape():
    rid = new_request_id()
    assert re.fullmatch(r"[0-9a-f]{12}", rid)


def test_safe_sanitizes_log_injection_and_formats_scalars():
    payload = "alice\nINFO bot.query: forged=1\r\nnext\tentry\x00\u2028秘密"
    safe = query_log._safe(payload)
    assert safe == "alice_INFO_bot.query:_forged_1_next_entry"
    assert not any(ch in safe for ch in "\r\n\t =")
    assert len(safe) <= 80

    assert query_log._safe(None) == "-"
    assert query_log._safe("") == "-"
    assert query_log._safe("   ") == "-"
    assert query_log._safe("秘密") == "-"
    assert query_log._safe(True) == "true"
    assert query_log._safe(False) == "false"
    assert query_log._safe(0) == "0"
    assert query_log._safe(3.5) == "3.5"
    assert query_log._safe("a" * 100 + "\nadmin=1") == "a" * 80


def test_query_fingerprint_normalizes_whitespace_and_case():
    canonical = query_fingerprint("alpha beta gamma")
    assert re.fullmatch(r"[0-9a-f]{16}", canonical)
    assert query_fingerprint(" \tAlpha\n BETA\r\n gamma  ") == canonical
    assert query_fingerprint("Straße") == query_fingerprint("STRASSE")
    assert query_fingerprint("alpha beta gamma!") != canonical
    assert query_fingerprint("alpha beta delta") != canonical
    assert query_fingerprint("") == query_fingerprint(" \t\n ")


def test_beijing_date_rolls_at_beijing_midnight():
    before_midnight = datetime(2024, 1, 1, 15, 59, 59, 999999, tzinfo=timezone.utc)
    at_midnight = datetime(2024, 1, 1, 16, 0, 0, tzinfo=timezone.utc)
    assert query_log.beijing_date(before_midnight.timestamp()) == "2024-01-01"
    assert query_log.beijing_date(at_midnight.timestamp()) == "2024-01-02"


def test_query_fingerprint_rotates_at_beijing_day_boundary(monkeypatch):
    current_day = {"value": "2024-01-01"}
    monkeypatch.setattr(query_log, "beijing_date", lambda: current_day["value"])
    text = "Sensitive Query 2024"

    day_one = query_fingerprint(text)
    assert query_fingerprint("  sensitive   query 2024 ") == day_one

    current_day["value"] = "2024-01-02"
    day_two = query_fingerprint(text)
    assert day_two != day_one
    assert re.fullmatch(r"[0-9a-f]{16}", day_two)

    current_day["value"] = "2024-01-01"
    assert query_fingerprint(text) == day_one


def test_query_fingerprint_is_keyed_without_plaintext_across_restarts(monkeypatch):
    monkeypatch.setattr(query_log, "beijing_date", lambda: "2024-01-01")
    text = "敏感查询原文-SENSITIVE-9384"
    normalized = text.casefold().encode("utf-8")
    digest = query_fingerprint(text)
    assert re.fullmatch(r"[0-9a-f]{16}", digest)
    assert text not in digest
    assert digest != hashlib.sha256(normalized).hexdigest()[:16]

    monkeypatch.setattr(query_log, "_FINGERPRINT_KEY", b"\x01" * 32)
    keyed_a = query_fingerprint(text)
    monkeypatch.setattr(query_log, "_FINGERPRINT_KEY", b"\x02" * 32)
    keyed_b = query_fingerprint(text)
    assert keyed_a == keyed_a.lower() and re.fullmatch(r"[0-9a-f]{16}", keyed_a)
    assert keyed_b == keyed_b.lower() and re.fullmatch(r"[0-9a-f]{16}", keyed_b)
    # 模拟进程重启：新的随机主密钥使同一日期、同一查询的指纹变化。
    assert keyed_a != keyed_b


def test_result_bytes_for_text_uses_utf8_byte_length():
    assert result_bytes(SimpleNamespace(kind="text", text="A你😀")) == 8
    assert result_bytes(SimpleNamespace(kind="text", text="")) == 0
    assert result_bytes(SimpleNamespace(kind="text", text=None)) == 0
    assert result_bytes(SimpleNamespace(kind="text")) == 0


def test_result_bytes_for_file_missing_and_empty(tmp_path):
    file_path = tmp_path / "result.bin"
    file_path.write_bytes(b"\x00abc\xff")
    empty_path = tmp_path / "empty.bin"
    empty_path.write_bytes(b"")
    missing_path = tmp_path / "missing.bin"

    assert result_bytes(SimpleNamespace(kind="file", file_path=file_path)) == 5
    assert result_bytes(SimpleNamespace(kind="file", file_path=str(file_path))) == 5
    assert result_bytes(SimpleNamespace(kind="file", file_path=empty_path)) == 0
    assert result_bytes(SimpleNamespace(kind="file", file_path=missing_path)) == 0
    assert result_bytes(
        SimpleNamespace(kind="file", file_path=missing_path, text="不应按正文计数")
    ) == 0
    assert result_bytes(SimpleNamespace(kind="file")) == 0
    assert result_bytes(SimpleNamespace(kind="error", text="不应计数")) == 0
    assert result_bytes(object()) == 0


def test_finish_trace_logs_once_and_excludes_query_and_result_bodies(monkeypatch):
    lines = []

    def capture_info(msg, *args):
        lines.append(msg % args)

    monkeypatch.setattr(query_log.log, "info", capture_info)
    original_query = "PRIVATE_QUERY_SENTINEL_9384"
    result_body = "私密结果正文_RESULT_SENTINEL_7721"
    fingerprint = query_fingerprint(original_query)
    trace = QueryTrace(
        kind="jr",
        query_hash=fingerprint,
        request_id="0123456789ab",
        started=time.monotonic() - 0.25,
        cache_hit=False,
        account_tail="4321",
        membership="free",
        path="text",
        pages=2,
        total_pages=3,
        incomplete=True,
        attempts=1,
    )

    finish_trace(trace, SimpleNamespace(ok=True, kind="text", text=result_body))
    assert trace.finished is True
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("query_done ")
    assert f"qhash={fingerprint}" in line
    assert "request_id=0123456789ab" in line
    assert "result_kind=text" in line
    assert f"result_bytes={len(result_body.encode('utf-8'))}" in line
    assert "pages=2 total_pages=3 incomplete=true attempts=1" in line
    assert "error=-" in line
    assert "\n" not in line and "\r" not in line
    assert original_query not in line
    assert result_body not in line
    duration_match = re.search(r"duration_ms=(\d+)$", line)
    assert duration_match is not None
    assert int(duration_match.group(1)) >= 200

    finish_trace(
        trace,
        SimpleNamespace(ok=False, kind="error", text="SECOND_RESULT_SENTINEL_4455"),
    )
    assert trace.finished is True
    assert len(lines) == 1


def test_setup_logging_is_idempotent(tmp_path, isolated_logging_state):
    root = isolated_logging_state
    unrelated = logging.NullHandler()
    root.addHandler(unrelated)
    cfg = _cfg(tmp_path)

    first = setup_logging(cfg)
    after_first = list(root.handlers)
    assert first in after_first
    assert unrelated in after_first
    assert [h for h in after_first if getattr(h, "_cxbot_managed", False)] == [first]

    second = setup_logging(cfg)
    assert second is not first
    assert second in root.handlers
    assert first not in root.handlers
    assert root.handlers.count(second) == 1
    assert len(root.handlers) == len(after_first)
    assert [h for h in root.handlers if getattr(h, "_cxbot_managed", False)] == [second]
    assert unrelated in root.handlers
    assert first.stream is None or first.stream.closed


def test_setup_logging_rotating_config_and_beijing_time(tmp_path, isolated_logging_state):
    cfg = _cfg(tmp_path)
    handler = setup_logging(cfg)

    assert isinstance(handler, RotatingFileHandler)
    assert Path(handler.baseFilename) == cfg.log_file.resolve()
    assert handler.maxBytes == 10 * 1024 * 1024
    assert handler.backupCount == 5
    assert handler.encoding == "utf-8"
    assert handler.formatter is not None

    converter = handler.formatter.converter
    winter = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()
    summer = datetime(2024, 7, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()
    assert converter(winter)[:6] == (2024, 1, 1, 8, 0, 0)
    assert converter(summer)[:6] == (2024, 7, 1, 8, 0, 0)

    record = logging.LogRecord("bot.test", logging.INFO, __file__, 1, "hello", (), None)
    record.created = winter
    record.msecs = 0
    assert handler.formatter.formatTime(record) == "2024-01-01 08:00:00,000"


@pytest.mark.parametrize(
    "phone",
    [
        "+86 (138) 0013-8000",
        "(138)0013-8000",
        "138.0013.8000",
        "138   0013    8000",
        "+86   138   0013   8000",
        "0086-138-0013-8000",
    ],
)
def test_redaction_filter_masks_formatted_phone_variants(phone):
    flt = RedactionFilter()
    record = logging.LogRecord(
        "bot.test", logging.INFO, __file__, 1, "phone=%s", (phone,), None
    )
    assert flt.filter(record) is True
    assert record.getMessage() == "phone=[PHONE:****8000]"
    assert flt.filter(record) is True
    assert record.getMessage() == "phone=[PHONE:****8000]"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("old id 110105491231002 end", "old id [ID:110105*****1002] end"),
        ("id=a11010519491231002Xz", "id=a[ID:110105********002X]z"),
        ("id=a11010519491231002xz", "id=a[ID:110105********002x]z"),
    ],
)
def test_redaction_filter_masks_legacy_and_letter_adjacent_id_cards(text, expected):
    flt = RedactionFilter()
    record = logging.LogRecord("bot.test", logging.INFO, __file__, 1, "%s", (text,), None)
    assert flt.filter(record) is True
    assert record.getMessage() == expected
    assert flt.filter(record) is True
    assert record.getMessage() == expected


@pytest.mark.parametrize(
    "identifier",
    [
        "request_id=13800138000a",
        "request_id=13800138000F",
        "hash=abcdef13800138000abcdef",
        "hash=abcdef+8613800138000",
    ],
)
def test_redaction_filter_leaves_hex_request_ids_and_fingerprints_intact(identifier):
    flt = RedactionFilter()
    record = logging.LogRecord(
        "bot.test", logging.INFO, __file__, 1, "%s", (identifier,), None
    )
    assert flt.filter(record) is True
    assert record.getMessage() == identifier


def _lowercase_percent_escapes(value: str) -> str:
    """仅小写百分号转义的十六进制字母，同时覆盖双重编码的 %25XX。"""
    value = re.sub(r"%25[0-9A-Fa-f]{2}", lambda match: match.group(0).lower(), value)
    return re.sub(r"%[0-9A-Fa-f]{2}", lambda match: match.group(0).lower(), value)


def test_redaction_filter_masks_token_case_variants_and_double_encoding():
    token = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
    encoded = urllib.parse.quote(token, safe="")
    double_encoded = urllib.parse.quote(encoded, safe="")
    assert "%3A" in encoded and "%253A" in double_encoded
    variants = (
        token,
        encoded,
        _lowercase_percent_escapes(encoded),
        urllib.parse.quote_plus(token),
        double_encoded,
        _lowercase_percent_escapes(double_encoded),
    )
    assert "%3a" in variants[2] and "%253a" in variants[5]
    flt = RedactionFilter((token,))
    for variant in variants:
        record = logging.LogRecord(
            "bot.test", logging.INFO, __file__, 1, "value=%s", (variant,), None
        )
        assert flt.filter(record) is True
        assert record.getMessage() == "value=[REDACTED]"
        assert flt.filter(record) is True
        assert record.getMessage() == "value=[REDACTED]"


def test_redaction_filter_masks_unknown_token_in_raw_and_encoded_telegram_urls():
    unknown_token = "987654:UNKNOWN_SENTINEL_TOKEN_12345678901234567890"
    url = f"https://api.telegram.org/bot{unknown_token}/sendMessage?chat_id=100"
    encoded_url = urllib.parse.quote(url, safe="")
    double_encoded_url = urllib.parse.quote(encoded_url, safe="")
    variants = (
        url,
        "HTTPS://API.TELEGRAM.ORG" + url[len("https://api.telegram.org"):],
        urllib.parse.quote(url),
        encoded_url,
        _lowercase_percent_escapes(encoded_url),
        double_encoded_url,
        _lowercase_percent_escapes(double_encoded_url),
    )
    assert "%3a" in variants[4] and "%253a" in variants[6]
    flt = RedactionFilter()
    for variant in variants:
        record = logging.LogRecord(
            "bot.test", logging.INFO, __file__, 1, "url=%s end", (variant,), None
        )
        assert flt.filter(record) is True
        redacted = record.getMessage()
        assert redacted.startswith("url=") and redacted.endswith(" end")
        assert unknown_token not in redacted
        assert "UNKNOWN_SENTINEL_TOKEN" not in redacted
        assert "987654" not in redacted
        assert "[REDACTED]" in redacted
        assert flt.filter(record) is True
        assert record.getMessage() == redacted


def test_setup_logging_redacts_existing_root_handlers_without_touching_their_config(
    tmp_path, isolated_logging_state
):
    root = isolated_logging_state
    cfg = _cfg(tmp_path)
    stream = io.StringIO()
    existing = logging.StreamHandler(stream)
    existing.setLevel(logging.WARNING)
    original_formatter = logging.Formatter("EXISTING:%(name)s:%(levelname)s:%(message)s")
    existing.setFormatter(original_formatter)
    custom_filter = logging.Filter("bot.privacy")
    existing.addFilter(custom_filter)
    root.addHandler(existing)
    logger = logging.getLogger("bot.privacy")

    first = setup_logging(cfg)
    assert existing in root.handlers
    assert existing.level == logging.WARNING
    assert existing.formatter is original_formatter
    assert custom_filter in existing.filters
    first_filters = [
        item for item in existing.filters if getattr(item, "_cxbot_managed_filter", False)
    ]
    assert len(first_filters) == 1 and first_filters[0] is first.filters[0]

    message = "token=%s phone=%s"
    logger.warning(message, cfg.bot_token, "+86 (138) 0013-8000")
    first_output = stream.getvalue()
    assert first_output.startswith("EXISTING:bot.privacy:WARNING:")
    assert cfg.bot_token not in first_output
    assert "13800138000" not in first_output
    assert "[REDACTED]" in first_output and "[PHONE:****8000]" in first_output
    first.flush()
    file_output = cfg.log_file.read_text(encoding="utf-8")
    assert cfg.bot_token not in file_output and "13800138000" not in file_output

    second = setup_logging(cfg)
    assert existing in root.handlers
    assert existing.formatter is original_formatter
    assert existing.level == logging.WARNING
    assert custom_filter in existing.filters
    second_filters = [
        item for item in existing.filters if getattr(item, "_cxbot_managed_filter", False)
    ]
    assert len(second_filters) == 1 and len(existing.filters) == 2
    assert second_filters[0] is second.filters[0] and second_filters[0] is not first_filters[0]
    assert [h for h in root.handlers if getattr(h, "_cxbot_managed", False)] == [second]

    stream.truncate(0)
    stream.seek(0)
    logger.warning(message, cfg.bot_token, "138.0013.8000")
    second_output = stream.getvalue()
    assert cfg.bot_token not in second_output
    assert "13800138000" not in second_output and "0013.8000" not in second_output
    assert "[REDACTED]" in second_output and "[PHONE:****8000]" in second_output
    assert existing.filters.count(custom_filter) == 1


def test_checkin_scheduled_task_name_uses_phone_tail_without_changing_business_keys(
    monkeypatch,
):
    phone = "8613800138000"
    account = SimpleNamespace(phone=phone)
    pool = SimpleNamespace(accounts={phone: account}, stopping=True)
    db = SimpleNamespace()
    service = CheckinService(pool, db)

    async def idle_scheduler(_account, _target):
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "_scheduler_loop", idle_scheduler)

    async def scenario():
        service.ensure_scheduled(asyncio.create_task)
        tasks = dict(service._tasks)
        expected_keys = {(phone, target.key) for target in TARGETS}
        assert set(tasks) == expected_keys
        assert set(service._tasks) == expected_keys
        for target in TARGETS:
            task = tasks[(phone, target.key)]
            assert task.get_name() == f"checkin:...8000:{target.name}"
            assert phone not in task.get_name() and "13800138000" not in task.get_name()
            assert "8000" in task.get_name()
        service.ensure_scheduled(asyncio.create_task)
        assert set(service._tasks) == expected_keys
        for key in expected_keys:
            assert service._tasks[key] is tasks[key]
        await asyncio.gather(*(_cancel(task) for task in tasks.values()))

    async def _cancel(task):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
