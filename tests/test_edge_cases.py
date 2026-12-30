"""未部署改动的边界回归测试：JR 预验额度、HW 缓存与 healthcheck。"""
from __future__ import annotations

import importlib.util
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bot.db as db_mod
import bot.jr as jr_mod

from bot.config import Config
from bot.db import CachedResult, Database, make_cache_key
from bot.hw import HWService
from bot.jr import JRService
from bot.targets import JR_FREE_COOLDOWN_SECONDS, JR_FREE_DAILY_LIMIT
from bot.userbots import Account, AccountState, UserbotPool


def _cfg(tmp_path: Path, **overrides) -> Config:
    values = dict(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        admin_id=100,
        api_id=1,
        api_hash="0123456789abcdef0123456789abcdef",
        database=tmp_path / "bot.db",
        sessions_dir=tmp_path / "sessions",
        log_file=tmp_path / "bot.log",
        cache_dir=tmp_path / "cache",
        reply_timeout=2.0,
        export_timeout=2.0,
    )
    values.update(overrides)
    return Config(**values)


def _message(
    mid: int,
    text: str = "",
    *,
    sender_id: int = 777,
    reply_to: int | None = None,
    out: bool = False,
    buttons=None,
    media=None,
    document=None,
    file_name: str | None = None,
):
    return SimpleNamespace(
        id=mid,
        text=text,
        sender_id=sender_id,
        peer_id=SimpleNamespace(user_id=sender_id),
        reply_to_msg_id=reply_to,
        reply_to=None,
        buttons=buttons,
        document=document,
        media=media,
        file=SimpleNamespace(name=file_name) if file_name else None,
        out=out,
        edit_date=None,
        click=AsyncMock(return_value=SimpleNamespace(message="")),
    )


def _pool_with_account(cfg: Config, db: Database, phone: str, client):
    pool = UserbotPool(cfg, db)
    account = Account(phone, cfg.sessions_dir / f"{phone}.session", client, AccountState.ONLINE)
    pool.accounts[phone] = account
    return pool, account


def _jr_client(reply_text: str = "未找到相关信息"):
    return SimpleNamespace(
        is_connected=lambda: True,
        send_message=AsyncMock(return_value=_message(1, "probe", out=True)),
        get_messages=AsyncMock(return_value=[_message(2, reply_text, reply_to=1)]),
    )


def _hw_client(output: str):
    return SimpleNamespace(
        is_connected=lambda: True,
        send_message=AsyncMock(return_value=_message(10, "q", out=True)),
        get_messages=AsyncMock(return_value=[_message(11, output, reply_to=10)]),
    )


def _freeze_beijing_day(monkeypatch, day: str = "2026-06-15") -> str:
    monkeypatch.setattr(jr_mod, "beijing_date", lambda: day)
    monkeypatch.setattr(db_mod, "beijing_date", lambda: day)
    return day


def _load_healthcheck():
    path = Path(__file__).resolve().parents[1] / "scripts" / "healthcheck.py"
    spec = importlib.util.spec_from_file_location("cxbot_healthcheck_edge", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


async def test_jr_claim_daily_usage_limit_and_next_day_boundary(tmp_path):
    db = await Database(tmp_path / "claim.db").open()
    try:
        limit = JR_FREE_DAILY_LIMIT
        for expected in range(1, limit + 1):
            assert await db.claim_jr_daily_usage("10001", limit, day="2026-06-15") == expected
        # 满额后重复 claim 均返回 None，已用量不再增加。
        assert await db.claim_jr_daily_usage("10001", limit, day="2026-06-15") is None
        assert await db.claim_jr_daily_usage("10001", limit, day="2026-06-15") is None
        assert (await db.all_jr_daily_usage("2026-06-15")) == {"10001": limit}
        # 跨到下一个北京时间自然日重新计数，昨日用量保留不变。
        assert await db.claim_jr_daily_usage("10001", limit, day="2026-06-16") == 1
        assert (await db.all_jr_daily_usage("2026-06-15")) == {"10001": limit}
        assert (await db.all_jr_daily_usage("2026-06-16")) == {"10001": 1}
    finally:
        await db.close()


async def test_jr_preverify_free_account_claims_last_quota_then_skips_same_day(tmp_path, monkeypatch):
    day = _freeze_beijing_day(monkeypatch)
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        phone = "10002"
        await db.set_jr_membership(phone, "free")
        for expected in range(1, JR_FREE_DAILY_LIMIT):
            assert await db.claim_jr_daily_usage(phone, JR_FREE_DAILY_LIMIT, day=day) == expected

        client = _jr_client()
        pool, account = _pool_with_account(cfg, db, phone, client)
        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace())
        before = time.time()
        result = await jr.preverify_account(account)
        after = time.time()

        # 4/5 未满额：预验可执行，并原子占用最后 1 次额度。
        assert result.status == "already_ok"
        assert client.send_message.await_count == 1
        assert (await db.all_jr_daily_usage(day)) == {phone: JR_FREE_DAILY_LIMIT}
        meta = await db.get_account_meta(phone)
        assert meta["jr_membership"] == "free"
        assert meta["jr_preverify_date"] == day
        assert before < meta["jr_cooldown_until"] <= after + JR_FREE_COOLDOWN_SECONDS

        # 当日已预验再次调用直接跳过，不再消耗额度或发起 RPC。
        second = await jr.preverify_account(account)
        assert second.status == "skipped" and "今日已预验" in second.reason
        assert client.send_message.await_count == 1
        assert client.get_messages.await_count == 1
        assert (await db.all_jr_daily_usage(day)) == {phone: JR_FREE_DAILY_LIMIT}
        assert (await db.get_account_meta(phone))["jr_cooldown_until"] == meta["jr_cooldown_until"]
    finally:
        await db.close()


async def test_jr_preverify_confirmed_free_account_full_quota_skips_without_rpc(tmp_path, monkeypatch):
    day = _freeze_beijing_day(monkeypatch)
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        phone = "10003"
        await db.set_jr_membership(phone, "free")
        for expected in range(1, JR_FREE_DAILY_LIMIT + 1):
            assert await db.claim_jr_daily_usage(phone, JR_FREE_DAILY_LIMIT, day=day) == expected
        before_meta = await db.get_account_meta(phone)

        client = _jr_client()
        pool, account = _pool_with_account(cfg, db, phone, client)
        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace())
        result = await jr.preverify_account(account)

        assert result.status == "skipped" and "额度" in result.reason
        assert client.send_message.await_count == 0
        assert client.get_messages.await_count == 0
        assert (await db.all_jr_daily_usage(day)) == {phone: JR_FREE_DAILY_LIMIT}
        meta = await db.get_account_meta(phone)
        assert meta["jr_membership"] == "free"
        assert meta["jr_preverify_date"] == ""
        assert meta["jr_cooldown_until"] == before_meta["jr_cooldown_until"] == 0.0
    finally:
        await db.close()


async def test_jr_preverify_confirmed_member_skips_without_claim_or_rpc(tmp_path, monkeypatch):
    day = _freeze_beijing_day(monkeypatch)
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        phone = "10004"
        await db.set_jr_membership(phone, "member")
        for expected in range(1, JR_FREE_DAILY_LIMIT):
            assert await db.claim_jr_daily_usage(phone, JR_FREE_DAILY_LIMIT, day=day) == expected

        client = _jr_client()
        pool, account = _pool_with_account(cfg, db, phone, client)
        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace())
        result = await jr.preverify_account(account)

        assert result.status == "skipped" and "会员" in result.reason
        assert client.send_message.await_count == 0
        assert client.get_messages.await_count == 0
        # 已确认会员不占免费额度：预验前后已用量保持不变。
        assert (await db.all_jr_daily_usage(day)) == {phone: JR_FREE_DAILY_LIMIT - 1}
        meta = await db.get_account_meta(phone)
        assert meta["jr_membership"] == "member"
        assert meta["jr_preverify_date"] == ""
    finally:
        await db.close()


async def test_hw_cache_ttl_zero_ignores_existing_cache_and_does_not_store(tmp_path):
    cfg = _cfg(tmp_path, hw_cache_ttl=0)
    db = await Database(cfg.database).open()
    try:
        query_text = "hw ttl zero query"
        cache_key = make_cache_key("hw", query_text)
        await db.set_cache(cache_key, CachedResult("text", text="旧缓存不应被读取"), 120)

        client = _hw_client("查询结果\n姓名：张三\n消耗 2 盒能")
        pool, _ = _pool_with_account(cfg, db, "20001", client)
        hw = HWService(cfg, pool, db=db)

        first = await hw.query(query_text)
        second = await hw.query(query_text)

        for result in (first, second):
            assert result.ok and result.kind == "text"
            assert not result.from_cache
            assert "姓名：张三" in result.text and "旧缓存" not in result.text
        # TTL=0 时既不读缓存也不写缓存，两次都必须回源真实查询。
        assert client.send_message.await_count == 2
        cached = await db.get_cache(cache_key)
        assert cached is not None and cached.text == "旧缓存不应被读取"
    finally:
        await db.close()


async def test_hw_file_cache_path_escape_falls_back_to_real_query(tmp_path):
    cfg = _cfg(tmp_path, hw_cache_ttl=60)
    db = await Database(cfg.database).open()
    try:
        outside_file = tmp_path / "outside-secret.txt"
        outside_file.write_text("OUTSIDE_SECRET", encoding="utf-8")
        query_text = "hw file cache escape"
        cache_key = make_cache_key("hw", query_text)
        escaped_path = cfg.cache_dir / ".." / "outside-secret.txt"
        await db.set_cache(
            cache_key,
            CachedResult("file", file_path=str(escaped_path), file_name="outside-secret.txt"),
            120,
        )

        client = _hw_client("查询结果\n姓名：真实查询\n消耗 1 盒能")
        pool, _ = _pool_with_account(cfg, db, "20002", client)
        hw = HWService(cfg, pool, db=db)
        result = await hw.query(query_text)

        assert result.ok and result.kind == "text" and not result.from_cache
        assert "真实查询" in result.text and "OUTSIDE_SECRET" not in result.text
        assert client.send_message.await_count == 1
        cached = await db.get_cache(cache_key)
        assert cached is not None and cached.result_type == "text" and "真实查询" in cached.text
    finally:
        await db.close()


async def test_hw_file_cache_missing_inside_root_falls_back_to_real_query(tmp_path):
    cfg = _cfg(tmp_path, hw_cache_ttl=60)
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    db = await Database(cfg.database).open()
    try:
        query_text = "hw file cache missing"
        cache_key = make_cache_key("hw", query_text)
        missing_path = cfg.cache_dir / "gone" / "deleted.txt"
        await db.set_cache(
            cache_key,
            CachedResult("file", file_path=str(missing_path), file_name="deleted.txt"),
            120,
        )

        client = _hw_client("查询结果\n姓名：回源成功\n消耗 3 盒能")
        pool, _ = _pool_with_account(cfg, db, "20003", client)
        hw = HWService(cfg, pool, db=db)
        result = await hw.query(query_text)

        assert result.ok and result.kind == "text" and not result.from_cache
        assert "回源成功" in result.text
        assert client.send_message.await_count == 1
        cached = await db.get_cache(cache_key)
        assert cached is not None and cached.result_type == "text" and "回源成功" in cached.text
    finally:
        await db.close()


def test_healthcheck_logs_old_future_and_rotation_boundaries(tmp_path, monkeypatch):
    hc = _load_healthcheck()
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=hc.BEIJING).timestamp()
    monkeypatch.setattr(hc, "time", SimpleNamespace(time=lambda: now))

    def line(delta: int, level: str = "ERROR", note: str = "event") -> str:
        ts = datetime.fromtimestamp(now + delta, hc.BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        sep = "," if level == "ERROR" else "."
        return f"{ts}{sep}123 [{level}] {note}\n"

    log_path = tmp_path / "bot.log"
    log_path.write_text(
        line(-600, note="lower_boundary_included")
        + line(-601, note="too_old_excluded")
        + line(300, "CRITICAL", "future_boundary_included")
        + line(301, note="too_future_excluded")
        + line(-5, "WARNING", "non_error_level_ignored"),
        encoding="utf-8",
    )
    # .1 在轮转窗口内；旧日志仍按时间戳排除。
    log_path.with_name("bot.log.1").write_text(
        line(-100, note="rotated_1_included")
        + line(-601, note="rotated_1_too_old")
        + line(301, note="rotated_1_too_future"),
        encoding="utf-8",
    )
    # 默认保留最近 5 个备份：.5 计入，.6 不计入。
    log_path.with_name("bot.log.5").write_text(
        line(-200, note="rotated_5_included"),
        encoding="utf-8",
    )
    log_path.with_name("bot.log.6").write_text(
        line(-20, note="rotated_6_beyond_default"),
        encoding="utf-8",
    )

    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=5)
    assert count == 4  # 当前日志 2 条 + .1 1 条 + .5 1 条
    assert ok and "4 条" in detail and "阈值 5" in detail
    ok, _, count = hc.check_logs(log_path, window_sec=600, threshold=4)
    assert count == 4 and not ok  # 达到阈值即不健康
    ok, _, count = hc.check_logs(log_path, window_sec=600, threshold=1, rotated_backups=1)
    assert count == 3 and not ok  # 仅当前日志 + .1
    ok, _, count = hc.check_logs(log_path, window_sec=600, threshold=1, rotated_backups=0)
    assert count == 2 and not ok  # 仅当前日志


def test_healthcheck_dry_run_reports_without_sending_or_persisting(tmp_path, monkeypatch, capsys):
    hc = _load_healthcheck()
    state_path = tmp_path / "state" / "alert_state.json"
    monkeypatch.setenv("HEALTH_STATE_PATH", str(state_path))
    monkeypatch.setenv("HEALTH_ALERT_REPEAT_SEC", "3600")
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda service: (True, "active"))
    monkeypatch.setattr(hc, "check_database", lambda path: (True, "ok"))
    monkeypatch.setattr("sys.argv", ["healthcheck.py", "--project-root", str(tmp_path), "--dry-run"])
    calls = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: calls.append((a, k)))

    monkeypatch.setattr(
        hc, "check_logs", lambda *a, **k: (False, "最近 10 分钟 ERROR/CRITICAL 4 条（阈值 3）", 4)
    )
    rc = hc.main()
    report = json.loads(capsys.readouterr().out)
    assert rc == 1 and report["healthy"] is False
    assert report["notify"] == {"due": True, "kind": "故障", "sent": False, "error": ""}
    assert calls == []
    assert not state_path.exists()

    # 已持久化故障状态时，dry-run 应只报告待恢复通知，不改写状态文件。
    state_path.parent.mkdir(parents=True, exist_ok=True)
    persisted = hc._default_state()
    persisted.update({"status": "unhealthy", "last_alert_at": 123.0, "last_notice": "故障"})
    state_path.write_text(json.dumps(persisted, ensure_ascii=False), encoding="utf-8")
    before = state_path.read_bytes()
    monkeypatch.setattr(
        hc, "check_logs", lambda *a, **k: (True, "最近 10 分钟 ERROR/CRITICAL 0 条（阈值 3）", 0)
    )
    rc = hc.main()
    report = json.loads(capsys.readouterr().out)
    assert rc == 0 and report["healthy"] is True
    assert report["notify"] == {"due": True, "kind": "恢复", "sent": False, "error": ""}
    assert calls == []
    assert state_path.read_bytes() == before


def test_healthcheck_failed_failure_alert_clears_without_false_recovery(tmp_path, monkeypatch, capsys):
    hc = _load_healthcheck()
    state_path = tmp_path / "state" / "alert_state.json"
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234")
    monkeypatch.setenv("ADMIN_ID", "100")
    monkeypatch.setenv("HEALTH_STATE_PATH", str(state_path))
    monkeypatch.setenv("HEALTH_ALERT_REPEAT_SEC", "3600")
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda service: (True, "active"))
    monkeypatch.setattr(hc, "check_database", lambda path: (True, "ok"))
    monkeypatch.setattr("sys.argv", ["healthcheck.py", "--project-root", str(tmp_path)])
    calls = []

    def fail(*args, **kwargs):
        calls.append(("attempt", args))
        raise RuntimeError("network down")

    monkeypatch.setattr(hc, "send_admin_message", fail)
    monkeypatch.setattr(hc, "check_logs", lambda *a, **k: (False, "boom", 3))
    assert hc.main() == 2
    capsys.readouterr()
    pending = json.loads(state_path.read_text(encoding="utf-8"))
    assert pending["status"] == "healthy"
    assert pending["pending_kind"] == "故障" and pending["pending_since"] > 0
    assert len(calls) == 1

    # 故障通知未送达前已恢复：清除待补发故障，不发送虚假的“恢复”通知。
    monkeypatch.setattr(hc, "check_logs", lambda *a, **k: (True, "ok", 0))
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: calls.append(("sent", a)))
    assert hc.main() == 0
    report = json.loads(capsys.readouterr().out)
    recovered = json.loads(state_path.read_text(encoding="utf-8"))
    assert report["healthy"] is True and report["notify"]["due"] is False
    assert len(calls) == 1
    assert recovered["status"] == "healthy"
    assert recovered["pending_kind"] == "" and recovered["pending_since"] == 0.0
    assert recovered["last_notice"] == ""
