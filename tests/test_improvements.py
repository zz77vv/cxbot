"""结构化日志、HW 短期缓存、巨人会员免验/重置与外部健康检查的回归测试。"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import Config, ConfigError
from bot.db import CachedResult, Database, make_cache_key
from bot.hw import HWService, extract_hw_text, is_hw_insufficient
from bot.jr import JRService
from bot.query_log import QueryTrace, finish_trace, query_fingerprint
from bot.userbots import Account, AccountState, UserbotPool


def _cfg(tmp_path: Path, **kw) -> Config:
    return Config(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        admin_id=100,
        api_id=1,
        api_hash="0123456789abcdef0123456789abcdef",
        database=tmp_path / "bot.db",
        sessions_dir=tmp_path / "sessions",
        log_file=tmp_path / "bot.log",
        cache_dir=tmp_path / "cache",
        reply_timeout=5.0,
        export_timeout=5.0,
        **kw,
    )


def _msg(mid, text="", *, sender_id=777, reply_to=None, out=False):
    return SimpleNamespace(
        id=mid,
        text=text,
        sender_id=sender_id,
        peer_id=SimpleNamespace(user_id=sender_id),
        reply_to_msg_id=reply_to,
        buttons=None,
        document=None,
        media=None,
        file=None,
        out=out,
        click=AsyncMock(return_value=SimpleNamespace(message="")),
    )


def _load_healthcheck():
    path = Path(__file__).resolve().parents[1] / "scripts" / "healthcheck.py"
    spec = importlib.util.spec_from_file_location("cxbot_healthcheck", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_query_log_is_redacted_and_has_required_fields(caplog):
    caplog.set_level(logging.INFO, logger="bot.query")
    secret_query = "Secret Person 522523197402204127"
    trace = QueryTrace(kind="jr", query_hash=query_fingerprint("  SECRET   person 522523197402204127 "))
    trace.path = "pages"
    trace.pages = 2
    trace.total_pages = 3
    finish_trace(trace, SimpleNamespace(ok=True, kind="text", text="隐藏的结果正文"))
    message = caplog.records[-1].message
    assert message.startswith("query_done kind=jr ")
    assert "path=pages" in message
    assert "pages=2 total_pages=3" in message
    assert "result_kind=text" in message
    assert "Secret Person" not in message and "隐藏的结果正文" not in message
    assert secret_query not in message and "522523197402204127" not in message
    assert "qhash=" in message and "duration_ms=" in message


def test_hw_cache_ttl_config(tmp_path):
    env = {
        "BOT_TOKEN": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        "ADMIN_ID": "100",
        "API_ID": "1",
        "API_HASH": "0123456789abcdef0123456789abcdef",
    }
    assert Config.load(root=tmp_path, environ=env).hw_cache_ttl == 120
    env["HW_CACHE_TTL"] = "0"
    assert Config.load(root=tmp_path, environ=env).hw_cache_ttl == 0
    env["HW_CACHE_TTL"] = "-1"
    with pytest.raises(ConfigError, match="HW_CACHE_TTL"):
        Config.load(root=tmp_path, environ=env)
    env["HW_CACHE_TTL"] = "abc"
    with pytest.raises(ConfigError, match="HW_CACHE_TTL"):
        Config.load(root=tmp_path, environ=env)


def test_config_parse_env_file_bom_export_and_env_priority(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text(
        "\ufeffexport BOT_TOKEN='file-token'\n"
        "ADMIN_ID=100\n"
        "API_ID=1\n"
        "API_HASH='0123456789abcdef0123456789abcdef'\n"
        "HW_CACHE_TTL=30\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "BOT_TOKEN": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
            "ADMIN_ID": "100",
            "API_ID": "1",
            "API_HASH": "0123456789abcdef0123456789abcdef",
            "HW_CACHE_TTL": "7",
        }
    )
    cfg = Config.load(root=root, environ=env)
    assert cfg.bot_token.endswith("ABCDEFGHIJKLMNOPQRSTUVWXYZ1234")
    assert cfg.hw_cache_ttl == 7


async def test_db_reset_jr_membership_and_ping(tmp_path):
    db = await Database(tmp_path / "bot.db").open()
    try:
        await db.ping(write=True)
        ready = await db.fetchone("SELECT value FROM health_state WHERE key='bot_check'")
        assert ready and ready["value"] == "ok"
        await db.set_jr_membership("10001", "free")
        await db.set_jr_membership("10002", "member")
        await db.set_jr_membership("10003", "member")
        assert await db.reset_jr_membership(["10002"]) == 1
        m2 = await db.get_account_meta("10002")
        assert m2["jr_membership"] == "unknown" and m2["jr_membership_checked_at"] == 0
        assert (await db.get_account_meta("10001"))["jr_membership"] == "free"
        assert await db.reset_jr_membership(None) == 3
        for phone in ("10001", "10002", "10003"):
            meta = await db.get_account_meta(phone)
            assert meta["jr_membership"] == "unknown" and meta["jr_membership_checked_at"] == 0
    finally:
        await db.close()


async def test_db_claim_jr_daily_usage_is_atomic_and_reset_preserves_member(tmp_path):
    db = await Database(tmp_path / "bot.db").open()
    try:
        assert await db.claim_jr_daily_usage("10001", 2) == 1
        assert await db.claim_jr_daily_usage("10001", 2) == 2
        assert await db.claim_jr_daily_usage("10001", 2) is None
        assert (await db.all_jr_daily_usage())["10001"] == 2
        assert await db.reset_jr_membership(None) == 0
        await db.set_jr_membership("10001", "member")
        await db.set_jr_cooldown("10001", 1234567890.0, force_free=True)
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "member"
    finally:
        await db.close()


def test_hw_extract_rejects_short_or_status_only_messages():
    def m(text):
        return SimpleNamespace(text=text, media=None)

    assert extract_hw_text(m("查询结果\n姓名：张三\n消耗 2 盒能"))
    assert extract_hw_text(m("查询结果")) == ""
    assert extract_hw_text(m("查询结果\n正在查询中")) == ""
    assert is_hw_insufficient(m("查询结果\n❌ 盒能不足，请充值"))
    assert not is_hw_insufficient(m("查询结果\n余额：10\n姓名：张三"))


async def test_hw_short_cache_hit_and_expiry(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="bot.query")
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(10, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(11, "查询结果\n姓名：张三\n消耗 2 盒能", reply_to=10)]),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        hw = HWService(cfg, pool, db=db)

        r1 = await hw.query("同一查询 cache key")
        assert r1.ok and r1.kind == "text" and not r1.from_cache
        r2 = await hw.query("同一查询 cache key")
        assert r2.ok and r2.from_cache and r2.text == r1.text
        assert client.send_message.await_count == 1

        lines = [r.message for r in caplog.records if r.message.startswith("query_done kind=hw ")]
        assert len(lines) == 2
        assert "cache_hit=false" in lines[0] and "path=text" in lines[0]
        assert "cache_hit=true" in lines[1] and "path=cache" in lines[1]
        assert "result_kind=text" in lines[1] and "account_tail=-" in lines[1]
        assert "同一查询" not in lines[0] + lines[1]

        # 过期后重新走真实查询
        key = make_cache_key("hw", "同一查询 cache key")
        await db.set_cache(key, CachedResult("text", text="stale"), -1)
        r3 = await hw.query("同一查询 cache key")
        assert r3.ok and not r3.from_cache
        assert client.send_message.await_count == 2
    finally:
        await db.close()


async def test_jr_cache_hit_structured_log(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="bot.query")
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        await db.set_cache(make_cache_key("jr", "jr log query"), CachedResult("text", text="cached body"), 60)
        pool = UserbotPool(cfg, db)
        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace())
        res = await jr.query("jr log query")
        assert res.ok and res.from_cache and res.text == "cached body"
        line = [r.message for r in caplog.records if r.message.startswith("query_done kind=jr ")][-1]
        assert "cache_hit=true" in line and "path=cache" in line
        assert "result_kind=text" in line
        assert "jr log query" not in line and "cached body" not in line
    finally:
        await db.close()


async def test_jr_preverify_skips_member_unless_forced(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        await db.set_jr_membership("10001", "member")
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "probe", out=True)),
            get_messages=AsyncMock(return_value=[_msg(2, "未找到相关信息", reply_to=1)]),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        pool.accounts["10001"] = acc
        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace())
        normal = await jr.preverify_account(acc)
        assert normal.status == "skipped" and "会员" in normal.reason
        assert client.send_message.await_count == 0
        force = await jr.preverify_account(acc, force=True)
        assert force.status == "already_ok"
        assert client.send_message.await_count == 1
    finally:
        await db.close()


async def test_jr_preverify_skips_free_account_with_full_daily_quota(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        for _ in range(5):
            assert await db.claim_jr_daily_usage("10002", 5) is not None
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "probe", out=True)),
            get_messages=AsyncMock(return_value=[_msg(2, "未找到相关信息", reply_to=1)]),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10002", tmp_path / "2.session", client, AccountState.ONLINE)
        pool.accounts["10002"] = acc
        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace())
        result = await jr.preverify_account(acc)
        assert result.status == "skipped" and "额度" in result.reason
        assert client.send_message.await_count == 0
        assert (await db.get_account_meta("10002"))["jr_membership"] == "unknown"
    finally:
        await db.close()


def test_healthcheck_database_is_read_only_and_logs_rotation(tmp_path):
    hc = _load_healthcheck()
    db_path = tmp_path / "bot.db"
    ok, detail = hc.check_database(db_path)
    assert not ok and "不存在" in detail
    db = Database(db_path)
    asyncio.run(db.open())
    asyncio.run(db.close())
    # mode=ro 保证数据库内容不变；SQLite 在 WAL 模式打开时可能创建空的 -wal/-shm sidecar。
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    ok, detail = hc.check_database(db_path)
    assert ok and detail.startswith("ok")
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before

    import time
    now = time.time()
    fmt = lambda ts: datetime.fromtimestamp(ts, hc.BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    log_path = tmp_path / "bot.log"
    log_path.with_name("bot.log.1").write_text(
        "".join(f"{fmt(now - 120)},123 [ERROR] old rotated {i}\n" for i in range(2))
    )
    log_path.write_text(
        "".join(f"{fmt(now - 10)},123 [ERROR] recent {i}\n" for i in range(1))
    )
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=4)
    assert ok and count == 3  # 当前 1 条 + 轮转 2 条
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=3)
    assert not ok and count == 3  # 达到阈值即不健康
    log_path.write_text(
        "".join(f"{fmt(now - 10)},123 [ERROR] recent {i}\n" for i in range(2))
        + f"{fmt(now - 1000)},123 [ERROR] stale\n"
        + f"{fmt(now + 600)},123 [ERROR] future_skew\n"
        + f"{fmt(now - 5)},123 [CRITICAL] critical\n"
    )
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=5)
    assert not ok and count == 5  # 2 当前 ERROR + 2 轮转 ERROR + 1 CRITICAL；过期/超未来排除

    env = tmp_path / ".env"
    env.write_text("export BOT_TOKEN='1:abc'\nADMIN_ID=100\n# c\n", encoding="utf-8-sig")
    parsed = hc.parse_env_file(env)
    assert parsed["BOT_TOKEN"] == "1:abc" and parsed["ADMIN_ID"] == "100"


def test_healthcheck_alert_state_machine():
    hc = _load_healthcheck()
    state = hc._default_state()
    now = 1000.0
    assert hc.plan_notice(False, state, now, 3600) == "故障"
    assert hc.plan_notice(True, state, now, 3600) == ""
    state["status"] = "unhealthy"
    state["last_alert_at"] = now
    assert hc.plan_notice(False, state, now + 30, 3600) == ""
    assert hc.plan_notice(False, state, now + 3601, 3600) == "仍未恢复"
    assert hc.plan_notice(True, state, now + 4000, 3600) == "恢复"
    # 通知失败保留 pending_kind：同一种故障重复告警不丢失，恢复失败时下一轮仍补发恢复
    state["pending_kind"] = "故障"
    assert hc.plan_notice(False, state, now + 4000, 3600) == "故障"
    state["pending_kind"] = "恢复"
    assert hc.plan_notice(True, state, now + 4000, 3600) == "恢复"
    assert hc.plan_notice(False, state, now + 30, 3600) == ""
    assert hc.plan_notice(False, state, now + 3601, 3600) == "仍未恢复"


def test_healthcheck_notify_failure_returns_2_and_retries(tmp_path, monkeypatch):
    hc = _load_healthcheck()
    state_path = tmp_path / "data" / "health" / "alert_state.json"
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234")
    monkeypatch.setenv("ADMIN_ID", "100")
    monkeypatch.setenv("HEALTH_STATE_PATH", str(state_path))
    monkeypatch.setenv("HEALTH_ALERT_REPEAT_SEC", "3600")
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda s: (True, "active"))
    monkeypatch.setattr(hc, "check_database", lambda p: (True, "ok"))
    monkeypatch.setattr(hc, "check_logs", lambda *a, **k: (False, "boom", 3))
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("network down")

    monkeypatch.setattr(hc, "send_admin_message", fail)
    monkeypatch.setattr("sys.argv", ["healthcheck.py", "--project-root", str(tmp_path)])
    assert hc.main() == 2
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "healthy" and state["pending_kind"] == "故障"

    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: calls.append(a))
    assert hc.main() == 1
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "unhealthy" and state["pending_kind"] == ""
    assert state["last_alert_at"] > 0
    assert len(calls) == 2

    # 同一故障在重复间隔内不重复发消息
    assert hc.main() == 1
    assert len(calls) == 2

    monkeypatch.setattr(hc, "check_logs", lambda *a, **k: (True, "ok", 0))
    assert hc.main() == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "healthy" and len(calls) == 3

    # 恢复通知失败：保持 unhealthy 并记住待补发恢复，下一轮健康时补发
    state["status"] = "unhealthy"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(hc, "send_admin_message", fail)
    assert hc.main() == 2
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "unhealthy" and state["pending_kind"] == "恢复"
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: calls.append(a))
    assert hc.main() == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "healthy" and state["pending_kind"] == ""
