"""协议号日志隐私回归：调用点只写尾号，过滤器兜底且不破坏普通日志。"""
from __future__ import annotations

import logging
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import bot.checkin as checkin_module
from bot.balance import BalanceService
from bot.checkin import CheckinService
from bot.config import Config
from bot.db import Database
from bot.logging_setup import (
    RedactionFilter,
    SafeRedactFilter,
    phone_tail,
    setup_logging,
)
from bot.targets import JR
from bot.userbots import Account, AccountState, UserbotPool


PHONE = "8613800138000"
TAIL = "8000"
MOBILE = "13800138000"
MOBILE_TAIL = "8000"
ID_CARD = "11010519491231002X"


def _cfg(tmp_path: Path) -> Config:
    return Config(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        admin_id=100,
        api_id=1,
        api_hash="0123456789abcdef0123456789abcdef",
        database=tmp_path / "bot.db",
        sessions_dir=tmp_path / "sessions",
        log_file=tmp_path / "bot.log",
        cache_dir=tmp_path / "cache",
        reply_timeout=1.0,
        export_timeout=1.0,
    )


def _assert_privacy_fields(text: str, function_name: str, *, with_target: bool = False) -> None:
    assert PHONE not in text
    assert f"phone_tail={TAIL}" in text
    if with_target:
        assert "target=巨人" in text
    assert "error_type=RuntimeError" in text
    assert f"({function_name})" in text


def test_phone_tail_and_redaction_filter_preserve_normal_logs_idempotently():
    assert phone_tail(PHONE) == TAIL
    assert phone_tail("") == "-"
    assert SafeRedactFilter is RedactionFilter

    flt = RedactionFilter(("secret-token",))
    normal = logging.LogRecord(
        "bot.test",
        logging.INFO,
        __file__,
        1,
        "正常日志 order=%s attempts=%d",
        ("A-100", 3),
        None,
    )
    assert flt.filter(normal) is True
    expected = "正常日志 order=A-100 attempts=3"
    assert normal.getMessage() == expected
    assert normal.args == ()
    assert flt.filter(normal) is True
    assert normal.getMessage() == expected

    sensitive = logging.LogRecord(
        "bot.test",
        logging.WARNING,
        __file__,
        1,
        "token=%s phone=%s mobile=%s id=%s tail=%s",
        ("secret-token", PHONE, MOBILE, ID_CARD, TAIL),
        None,
    )
    assert flt.filter(sensitive) is True
    once = sensitive.getMessage()
    assert "secret-token" not in once
    assert "[REDACTED]" in once
    assert PHONE not in once
    assert "[PHONE:****8000]" in once
    assert MOBILE not in once
    assert "[PHONE:****8000]" in once
    assert ID_CARD not in once
    assert "[ID:110105********002X]" in once
    assert f"tail={TAIL}" in once
    assert flt.filter(sensitive) is True
    assert sensitive.getMessage() == once


def test_redaction_filter_sanitizes_exceptions_idempotently():
    flt = RedactionFilter(("secret-token",))

    def fail():
        raise RuntimeError(f"boom secret-token {PHONE}")

    try:
        fail()
    except RuntimeError:
        record = logging.LogRecord(
            "bot.test",
            logging.ERROR,
            __file__,
            1,
            "失败 phone_tail=%s",
            (TAIL,),
            sys.exc_info(),
        )

    assert flt.filter(record) is True
    once = record.getMessage()
    assert once.startswith(f"失败 phone_tail={TAIL} error_type=RuntimeError")
    assert "secret-token" not in once
    assert PHONE not in once
    assert "test_phone_log_privacy.py:" in once
    assert "(fail)" in once
    assert record.exc_info is None
    assert record.exc_text is None
    assert flt.filter(record) is True
    assert record.getMessage() == once


def test_setup_logging_filters_persisted_phone_and_preserves_normal_line(tmp_path):
    cfg = _cfg(tmp_path)
    handler = setup_logging(cfg)
    logger = logging.getLogger("bot.test.phone_file")
    logger.setLevel(logging.INFO)
    try:
        logger.info("普通日志 request=%s pages=%d", "req-42", 2)
        logger.warning(
            "原始敏感日志 phone=%s mobile=%s id=%s token=%s api=%s",
            PHONE,
            MOBILE,
            ID_CARD,
            cfg.bot_token,
            cfg.api_hash,
        )
        handler.flush()
        content = cfg.log_file.read_text(encoding="utf-8")
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()

    assert "普通日志 request=req-42 pages=2" in content
    assert PHONE not in content
    assert MOBILE not in content
    assert ID_CARD not in content
    assert "[PHONE:****8000]" in content
    assert "[ID:110105********002X]" in content
    assert cfg.bot_token not in content
    assert cfg.api_hash not in content
    assert "[REDACTED]" in content


def test_warning_with_full_phone_and_id_is_redacted_by_handler():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SafeRedactFilter())
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger = logging.getLogger("bot.test.handler_privacy")
    logger.setLevel(logging.WARNING)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.warning("完整手机号 %s mobile=%s 身份证 %s", PHONE, MOBILE, ID_CARD)
    finally:
        logger.removeHandler(handler)
        handler.close()

    output = stream.getvalue()
    assert "WARNING" in output
    assert PHONE not in output
    assert MOBILE not in output
    assert ID_CARD not in output
    assert "[PHONE:****8000]" in output
    assert "[ID:110105********002X]" in output


def test_redaction_filter_does_not_touch_ordinary_numbers_or_timestamps():
    flt = RedactionFilter()
    samples = (
        "timestamp=1765785073",
        "timestamp_ms=1765785073123",
        "timestamp_us=1765785073123456",
        "timestamp_ns=1765785073123456789",
        "request_id=123456789012345678",
        "counter=12345678901",
        "build=20261215001",
        "datetime=2026-12-15 15:52:13.123456",
    )
    for text in samples:
        record = logging.LogRecord("bot.test", logging.INFO, __file__, 1, "%s", (text,), None)
        assert flt.filter(record) is True
        assert record.getMessage() == text


async def test_balance_exception_log_only_contains_tail(tmp_path, caplog):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        pool = UserbotPool(cfg, db)
        leaked = f"send failed +{PHONE}"

        async def fail_send(*args, **kwargs):
            raise RuntimeError(leaked)

        client = SimpleNamespace(is_connected=lambda: True, send_message=fail_send)
        acc = Account(PHONE, cfg.sessions_dir / f"{PHONE}.session", client, AccountState.ONLINE)
        pool.accounts[PHONE] = acc

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="bot.balance"):
            result = await BalanceService(pool, cache_ttl=60).query(acc, JR)

        assert result.ok is False
        assert result.value is None
        assert result.reason == "异常(RuntimeError)"
        assert acc.phone == PHONE and pool.accounts[PHONE] is acc
        text = caplog.text
        assert leaked not in text
        assert "查询积分失败" in text
        _assert_privacy_fields(text, "fail_send", with_target=True)
    finally:
        await db.close()


async def test_checkin_run_one_exception_log_only_contains_tail(tmp_path, caplog):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        pool = UserbotPool(cfg, db)
        leaked = f"checkin failed {PHONE}"

        async def fail_send(*args, **kwargs):
            raise RuntimeError(leaked)

        client = SimpleNamespace(is_connected=lambda: True, send_message=fail_send)
        acc = Account(PHONE, cfg.sessions_dir / f"{PHONE}.session", client, AccountState.ONLINE)
        pool.accounts[PHONE] = acc

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="bot.checkin"):
            result = await CheckinService(pool, db).run_one(acc, JR)

        assert result.status == "failed"
        assert result.reason == "RuntimeError"
        row = await db.get_checkin(PHONE, JR.key)
        assert row is not None and row["last_status"] == "failed"
        text = caplog.text
        assert leaked not in text
        assert "签到异常" in text
        _assert_privacy_fields(text, "fail_send", with_target=True)
    finally:
        await db.close()


async def test_checkin_scheduler_exception_log_only_contains_tail(monkeypatch, caplog):
    leaked = f"scheduler database failed {PHONE}"

    async def fail_init(*args, **kwargs):
        raise RuntimeError(leaked)

    pool = SimpleNamespace(stopping=False)
    db = SimpleNamespace(init_checkin=fail_init)
    service = CheckinService(pool, db)
    acc = SimpleNamespace(phone=PHONE)
    real_sleep = checkin_module.asyncio.sleep

    async def stop_after_failure(delay):
        assert delay == 60
        pool.stopping = True

    monkeypatch.setattr(checkin_module.asyncio, "sleep", stop_after_failure)
    try:
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="bot.checkin"):
            await service._scheduler_loop(acc, JR)
    finally:
        monkeypatch.setattr(checkin_module.asyncio, "sleep", real_sleep)

    assert pool.stopping is True
    text = caplog.text
    assert leaked not in text
    assert "签到调度异常" in text
    _assert_privacy_fields(text, "fail_init", with_target=True)


async def test_userbot_refresh_exception_log_only_contains_tail(tmp_path, caplog):
    cfg = _cfg(tmp_path)
    pool = UserbotPool(cfg, SimpleNamespace())
    leaked = f"connect failed {PHONE}"

    async def fail_connect():
        raise RuntimeError(leaked)

    client = SimpleNamespace(is_connected=lambda: False, connect=fail_connect)
    acc = Account(PHONE, cfg.sessions_dir / f"{PHONE}.session", client, AccountState.OFFLINE)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bot.userbots"):
        state = await pool.refresh(acc, reconnect=True)

    assert state == AccountState.ERROR and acc.state == AccountState.ERROR
    assert acc.error_type == "RuntimeError"
    text = caplog.text
    assert leaked not in text
    assert "协议号连接检查失败" in text
    _assert_privacy_fields(text, "fail_connect")


async def test_userbot_close_exception_log_only_contains_tail(tmp_path, caplog):
    cfg = _cfg(tmp_path)
    pool = UserbotPool(cfg, SimpleNamespace())
    leaked = f"disconnect failed {PHONE}"

    async def fail_disconnect():
        raise RuntimeError(leaked)

    client = SimpleNamespace(disconnect=fail_disconnect)
    acc = Account(PHONE, cfg.sessions_dir / f"{PHONE}.session", client, AccountState.ONLINE)
    pool.accounts[PHONE] = acc

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bot.userbots"):
        await pool.close()

    assert pool.stopping is True and acc.state == AccountState.OFFLINE
    text = caplog.text
    assert leaked not in text
    assert "断开协议号失败" in text
    _assert_privacy_fields(text, "fail_disconnect")


def test_load_sessions_logs_only_phone_tails(tmp_path, caplog):
    cfg = _cfg(tmp_path)
    cfg.sessions_dir.mkdir(parents=True)
    (cfg.sessions_dir / f"{PHONE}.session").write_bytes(b"")
    (cfg.sessions_dir / f"x{PHONE}.session").write_bytes(b"")

    def broken_factory(path):
        raise RuntimeError(f"cannot open {path} {PHONE}")

    pool = UserbotPool(cfg, SimpleNamespace(), client_factory=broken_factory)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bot.userbots"):
        accounts = pool.load_sessions()

    assert len(accounts) == 1 and accounts[0].phone == PHONE
    assert accounts[0].state == AccountState.ERROR
    assert accounts[0].error_type == "RuntimeError"
    messages = "\n".join(r.getMessage() for r in caplog.records if r.name == "bot.userbots")
    assert "跳过非规范 Session 文件 phone_tail=8000" in messages
    assert "加载 Session 失败 phone_tail=8000 error_type=RuntimeError" in messages
    assert "(broken_factory)" in messages
    assert PHONE not in caplog.text
    assert caplog.text.count(f"phone_tail={TAIL}") == 2
