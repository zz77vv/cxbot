"""JR 免费额度、会员预验、预验证结果判定和 query_done 日志的补充回归测试。"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot.db as db_mod
import bot.jr as jr_mod
from bot.balance import BalanceResult
from bot.config import Config
from bot.db import CachedResult, Database, beijing_date, make_cache_key
from bot.jr import JR_PREVERIFY_PROBE, JRService
from bot.targets import JR, JR_FREE_DAILY_LIMIT
from bot.userbots import Account, AccountState, UserbotPool


def _cfg(tmp_path) -> Config:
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
        jr_captcha_delay_min=0.0,
        jr_captcha_delay_max=0.0,
    )


@asynccontextmanager
async def _opened(tmp_path, **overrides):
    cfg = _cfg(tmp_path)
    if overrides:
        cfg = replace(cfg, **overrides)
    db = await Database(cfg.database).open()
    try:
        yield cfg, db
    finally:
        await db.close()


class _BlockingSemaphore:
    """替代 pool.rpc_sem，让任务确定地停在进入 rpc_slot 的等待点。"""

    def __init__(self):
        self.waiting = asyncio.Event()
        self.allow = asyncio.Event()

    async def __aenter__(self):
        self.waiting.set()
        await self.allow.wait()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ForbiddenSemaphore:
    """用于确认代码在获取 RPC 槽之前就已短路返回。"""

    def __init__(self):
        self.entered = False

    async def __aenter__(self):
        self.entered = True
        raise AssertionError("不应获取 RPC 槽")

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _msg(
    mid,
    text="",
    *,
    out=False,
    buttons=None,
    media=None,
    document=None,
    file_name=None,
    click_result="",
):
    return SimpleNamespace(
        id=mid,
        text=text,
        raw_text=text,
        entities=None,
        out=out,
        buttons=buttons,
        media=media,
        document=document,
        file=SimpleNamespace(name=file_name) if file_name else None,
        edit_date=None,
        click=AsyncMock(return_value=SimpleNamespace(message=click_result)),
    )


def _client(reply=None) -> SimpleNamespace:
    return SimpleNamespace(
        is_connected=lambda: True,
        send_message=AsyncMock(return_value=_msg(1, "probe", out=True)),
        get_messages=AsyncMock(return_value=[reply] if reply is not None else []),
    )


def _account(phone, client, tmp_path) -> Account:
    return Account(phone, tmp_path / f"{phone}.session", client, AccountState.ONLINE)


def _balances(value=50) -> SimpleNamespace:
    return SimpleNamespace(
        query=AsyncMock(return_value=BalanceResult(ok=True, value=value)),
        invalidate=lambda *a, **k: None,
        set_cached=lambda *a, **k: None,
    )


def _service(cfg, db, accounts, *, balances=None, ocr=None):
    pool = UserbotPool(cfg, db)
    for account in accounts:
        pool.accounts[account.phone] = account
    return JRService(
        cfg,
        db,
        pool,
        balances or _balances(),
        ocr or SimpleNamespace(recognize_captcha=AsyncMock()),
    )


async def test_jr_free_query_claims_quota_once_before_submit(tmp_path):
    query = "额度成功查询"
    async with _opened(tmp_path) as (cfg, db):
        usage_at_send = []

        async def send(peer, body):
            usage_at_send.append(await db.all_jr_daily_usage())
            return _msg(1, body, out=True)

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=send),
            get_messages=AsyncMock(return_value=[_msg(2, "🔍共1条信息\n姓名：张三")]),
        )
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])

        res = await jr.query(query)

        assert res.ok and res.kind == "text" and "姓名：张三" in res.text
        assert usage_at_send == [{"10001": 1}]
        assert await db.all_jr_daily_usage() == {"10001": 1}
        client.send_message.assert_awaited_once_with(JR.username, query)


async def test_jr_timeout_after_claim_logs_once_and_keeps_quota(tmp_path, caplog):
    secret_query = "TIMEOUT-QUERY-SECRET-张三"
    secret_body = "TIMEOUT-RESULT-BODY-SECRET"
    caplog.set_level(logging.INFO, logger="bot.query")
    async with _opened(tmp_path) as (cfg, db):
        client = _client()
        client.send_message = AsyncMock(side_effect=TimeoutError(secret_body))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])

        res = await jr.query(secret_query, request_id="0123456789ab")

        assert not res.ok and res.kind == "error"
        assert await db.all_jr_daily_usage() == {"10001": 1}
        client.send_message.assert_awaited_once()
        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("query_done kind=jr ")
        ]
        assert len(lines) == 1
        assert "error=exception:TimeoutError" in lines[0]
        assert "result_kind=error" in lines[0]
        assert "request_id=0123456789ab" in lines[0]
        assert secret_query not in lines[0] and secret_body not in lines[0]


async def test_jr_full_free_account_switches_to_next_before_submit(tmp_path):
    async with _opened(tmp_path) as (cfg, db):
        for phone in ("10001", "10002"):
            await db.set_jr_membership(phone, "free")
        for _ in range(JR_FREE_DAILY_LIMIT):
            assert await db.claim_jr_daily_usage("10001", JR_FREE_DAILY_LIMIT) is not None
        client_a = _client(_msg(2, "🔍共1条信息\n姓名：甲"))
        client_b = _client(_msg(2, "🔍共1条信息\n姓名：乙"))
        balances = _balances()
        jr = _service(
            cfg,
            db,
            [
                _account("10001", client_a, tmp_path),
                _account("10002", client_b, tmp_path),
            ],
            balances=balances,
        )

        res = await jr.query("满额换号查询")

        assert res.ok and "姓名：乙" in res.text
        client_a.send_message.assert_not_awaited()
        client_b.send_message.assert_awaited_once()
        # 仅剩 10002 一个候选号时直接跳过 /balance，避免多余指令
        balances.query.assert_not_awaited()
        assert await db.all_jr_daily_usage() == {
            "10001": JR_FREE_DAILY_LIMIT,
            "10002": 1,
        }


async def test_jr_all_free_accounts_full_fails_without_submitting(tmp_path):
    async with _opened(tmp_path) as (cfg, db):
        clients = []
        for phone in ("10001", "10002"):
            await db.set_jr_membership(phone, "free")
            for _ in range(JR_FREE_DAILY_LIMIT):
                assert await db.claim_jr_daily_usage(phone, JR_FREE_DAILY_LIMIT) is not None
            clients.append(_client(_msg(2, "🔍共1条信息\n姓名：不应出现")))
        balances = _balances()
        jr = _service(
            cfg,
            db,
            [_account(phone, client, tmp_path) for phone, client in zip(("10001", "10002"), clients)],
            balances=balances,
        )

        res = await jr.query("全部满额查询")

        assert not res.ok and res.kind == "error"
        assert res.fatal_batch
        assert "免费号今日额度已满" in res.reason
        for client in clients:
            client.send_message.assert_not_awaited()
        balances.query.assert_not_awaited()
        assert await db.all_jr_daily_usage() == {
            "10001": JR_FREE_DAILY_LIMIT,
            "10002": JR_FREE_DAILY_LIMIT,
        }


async def test_jr_lost_claim_race_switches_account_before_submitting(tmp_path, monkeypatch):
    async with _opened(tmp_path) as (cfg, db):
        real_claim = db.claim_jr_daily_usage
        claim_calls = []

        async def racing_claim(phone, limit, day=None):
            claim_calls.append(phone)
            if phone == "10001":
                return None
            return await real_claim(phone, limit, day)

        monkeypatch.setattr(db, "claim_jr_daily_usage", racing_claim)
        client_a = _client(_msg(2, "🔍共1条信息\n姓名：甲"))
        client_b = _client(_msg(2, "🔍共1条信息\n姓名：乙"))
        jr = _service(
            cfg,
            db,
            [
                _account("10001", client_a, tmp_path),
                _account("10002", client_b, tmp_path),
            ],
        )

        res = await jr.query("占用竞争查询")

        assert res.ok and "姓名：乙" in res.text
        assert claim_calls == ["10001", "10002"]
        client_a.send_message.assert_not_awaited()
        client_b.send_message.assert_awaited_once()
        assert await db.all_jr_daily_usage() == {"10002": 1}


async def test_jr_cache_hit_does_not_consume_quota_or_submit(tmp_path):
    query = "额度缓存查询"
    async with _opened(tmp_path) as (cfg, db):
        await db.set_cache(
            make_cache_key("jr", query),
            CachedResult("text", text="CACHED-BODY-SECRET"),
            60,
        )
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应上游提交"))
        balances = _balances()
        jr = _service(cfg, db, [_account("10001", client, tmp_path)], balances=balances)

        res = await jr.query(query)

        assert res.ok and res.from_cache and res.kind == "text"
        assert res.text == "CACHED-BODY-SECRET"
        client.send_message.assert_not_awaited()
        balances.query.assert_not_awaited()
        assert await db.all_jr_daily_usage() == {}


async def test_jr_member_bypasses_quota_and_auto_preverify(tmp_path, monkeypatch):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "member")

        async def forbidden_claim(*args, **kwargs):
            pytest.fail("已确认会员不应请求占用免费日额度")

        monkeypatch.setattr(db, "claim_jr_daily_usage", forbidden_claim)
        client = _client(_msg(2, "🔍共1条信息\n姓名：会员结果"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])

        res = await jr.query("会员查询")

        assert res.ok and "姓名：会员结果" in res.text
        client.send_message.assert_awaited_once_with(JR.username, "会员查询")
        assert await db.all_jr_daily_usage() == {}

        preverified = await jr.preverify_all()

        assert len(preverified) == 1 and preverified[0][0] == "10001"
        assert preverified[0][1].status == "skipped"
        assert "会员" in preverified[0][1].reason
        client.send_message.assert_awaited_once()
        assert await db.all_jr_daily_usage() == {}
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "member" and meta["jr_preverify_date"] == ""


@pytest.mark.parametrize(
    "reply_text",
    [
        "🔍共1条信息\n姓名：张三",
        "抱歉，未找到相关信息。",
        "未查询到相关信息",
        "未找到",
        "无查询结果",
    ],
    ids=[
        "real-text-result",
        "empty-not-found-sentence",
        "empty-not-queried",
        "empty-not-found-bare",
        "empty-no-result",
    ],
)
async def test_jr_preverify_marks_already_ok_for_real_text_or_empty_reply(tmp_path, reply_text):
    async with _opened(tmp_path) as (cfg, db):
        client = _client(_msg(2, reply_text))
        acc = _account("10001", client, tmp_path)
        jr = _service(cfg, db, [acc])

        res = await jr.preverify_account(acc)

        assert res.status == "already_ok"
        sent_target, sent_probe = client.send_message.await_args.args
        assert sent_target == JR.username
        assert len(sent_probe) == 18 and sent_probe[:17].isdigit() and sent_probe[17] in "0123456789X"
        meta = await db.get_account_meta("10001")
        assert meta["jr_preverify_date"] == beijing_date()
        assert await db.all_jr_daily_usage() == {"10001": 1}


@pytest.mark.parametrize(
    "reply_text",
    ["查询失败，请稍后再试", "系统繁忙", "服务异常", "积分不足，请充值"],
    ids=["query-failed", "system-busy", "service-error", "insufficient-points"],
)
async def test_jr_preverify_marks_failed_for_failed_or_unknown_reply(tmp_path, reply_text):
    async with _opened(tmp_path) as (cfg, db):
        client = _client(_msg(2, reply_text))
        acc = _account("10001", client, tmp_path)
        jr = _service(cfg, db, [acc])

        res = await jr.preverify_account(acc)

        assert res.status == "failed"
        meta = await db.get_account_meta("10001")
        assert meta["jr_preverify_date"] == ""


@pytest.mark.parametrize(
    ("error", "expected_error"),
    [
        (RuntimeError("SECRET-BODY runtime"), "exception:RuntimeError"),
        (TimeoutError("SECRET-BODY timeout"), "exception:TimeoutError"),
        (asyncio.CancelledError("SECRET-BODY cancel"), "cancelled"),
    ],
    ids=["exception", "timeout", "cancel"],
)
async def test_jr_query_wrapper_logs_once_for_exception_timeout_cancel(
    tmp_path, caplog, monkeypatch, error, expected_error
):
    secret_query = "WRAPPER-QUERY-SECRET-张三"
    caplog.set_level(logging.INFO, logger="bot.query")
    async with _opened(tmp_path) as (cfg, db):
        jr = _service(cfg, db, [])

        async def explode(*args, **kwargs):
            raise error

        monkeypatch.setattr(jr, "_query_impl", explode)

        with pytest.raises(type(error)):
            await jr.query(secret_query, request_id="0123456789ab")

        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("query_done kind=jr ")
        ]
        assert len(lines) == 1
        line = lines[0]
        assert line.startswith("query_done kind=jr ")
        assert f"error={expected_error}" in line
        assert "result_kind=error" in line
        assert "request_id=0123456789ab" in line
        assert "qhash=" in line
        assert secret_query not in line
        assert "SECRET-BODY" not in line


async def test_jr_real_cancellation_logs_once_keeps_quota_and_hides_body(tmp_path, caplog):
    secret_query = "CANCEL-QUERY-SECRET-李四"
    caplog.set_level(logging.INFO, logger="bot.query")
    async with _opened(tmp_path) as (cfg, db):
        entered = asyncio.Event()

        async def blocked_send(peer, body):
            entered.set()
            await asyncio.Event().wait()

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=blocked_send,
            get_messages=AsyncMock(),
        )
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        task = asyncio.create_task(jr.query(secret_query, request_id="abcdef012345"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert await db.all_jr_daily_usage() == {"10001": 1}
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("query_done kind=jr ")
        ]
        assert len(lines) == 1
        assert "error=cancelled" in lines[0]
        assert "result_kind=error" in lines[0]
        assert secret_query not in lines[0] and "李四" not in lines[0]
        assert await db.all_jr_daily_usage() == {"10001": 1}


async def test_jr_cancel_while_waiting_rpc_slot_does_not_charge_quota(tmp_path, caplog):
    secret_query = "SLOT-WAIT-CANCEL-SECRET-王五"
    caplog.set_level(logging.INFO, logger="bot.query")
    async with _opened(tmp_path) as (cfg, db):
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        gate = _BlockingSemaphore()
        jr.pool.rpc_sem = gate

        task = asyncio.create_task(jr.query(secret_query, request_id="111111111111"))
        try:
            await asyncio.wait_for(gate.waiting.wait(), timeout=2.0)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        client.send_message.assert_not_awaited()
        usage = await db.all_jr_daily_usage()
        assert usage.get("10001", 0) == 0
        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("query_done kind=jr ")
        ]
        assert len(lines) == 1
        assert "error=cancelled" in lines[0]
        assert secret_query not in lines[0]


async def test_jr_timeout_after_entering_send_keeps_quota_and_logs_once(tmp_path, caplog):
    secret_query = "SEND-TIMEOUT-SECRET-赵六"
    caplog.set_level(logging.INFO, logger="bot.query")
    async with _opened(tmp_path, reply_timeout=0.05) as (cfg, db):
        entered = asyncio.Event()

        async def entered_then_hang(peer, body):
            entered.set()
            await asyncio.Event().wait()

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=entered_then_hang,
            get_messages=AsyncMock(),
        )
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])

        res = await jr.query(secret_query, request_id="222222222222")

        assert entered.is_set()
        assert not res.ok and res.kind == "error"
        assert (await db.all_jr_daily_usage()).get("10001", 0) == 1
        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("query_done kind=jr ")
        ]
        assert len(lines) == 1
        assert "error=exception:TimeoutError" in lines[0]
        assert "result_kind=error" in lines[0]
        assert "request_id=222222222222" in lines[0]
        assert secret_query not in lines[0] and "赵六" not in lines[0]


async def test_jr_cancel_after_claim_before_dispatch_refunds_and_restores_cooldown(
    tmp_path, monkeypatch
):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        previous_cooldown = time.time() - 30.0
        await db.set_jr_cooldown("10001", previous_cooldown)
        original_set = db.set_jr_cooldown
        cooldown_written = asyncio.Event()

        async def commit_then_block(phone, until_at, **kwargs):
            await original_set(phone, until_at, **kwargs)
            cooldown_written.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(db, "set_jr_cooldown", commit_then_block)
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        task = asyncio.create_task(jr.query("PRE-DISPATCH-CANCEL"))
        try:
            await asyncio.wait_for(cooldown_written.wait(), timeout=2.0)
            assert (await db.all_jr_daily_usage()).get("10001", 0) == 1
            assert (await db.get_account_meta("10001"))["jr_cooldown_until"] > previous_cooldown
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        client.send_message.assert_not_awaited()
        assert (await db.all_jr_daily_usage()).get("10001", 0) == 0
        assert (await db.get_account_meta("10001"))["jr_cooldown_until"] == previous_cooldown


async def test_jr_exception_after_claim_before_dispatch_refunds_and_restores_cooldown(
    tmp_path, monkeypatch, caplog
):
    secret_query = "PRE-DISPATCH-EXCEPTION-QUERY-SECRET"
    caplog.set_level(logging.INFO, logger="bot.query")
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        previous_cooldown = time.time() - 30.0
        await db.set_jr_cooldown("10001", previous_cooldown)
        original_set = db.set_jr_cooldown

        async def commit_then_fail(phone, until_at, **kwargs):
            await original_set(phone, until_at, **kwargs)
            raise RuntimeError("SECRET-BEFORE-DISPATCH")

        monkeypatch.setattr(db, "set_jr_cooldown", commit_then_fail)
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])

        res = await jr.query(secret_query, request_id="333333333333")

        assert not res.ok and res.kind == "error"
        client.send_message.assert_not_awaited()
        assert (await db.all_jr_daily_usage()).get("10001", 0) == 0
        assert (await db.get_account_meta("10001"))["jr_cooldown_until"] == previous_cooldown
        lines = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("query_done kind=jr ")
        ]
        assert len(lines) == 1
        assert "error=exception:RuntimeError" in lines[0]
        assert secret_query not in lines[0] and "SECRET-BEFORE-DISPATCH" not in lines[0]


async def test_jr_cancel_during_claim_settles_and_refunds(tmp_path, monkeypatch):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        previous_cooldown = time.time() - 30.0
        await db.set_jr_cooldown("10001", previous_cooldown)
        original_claim = db.claim_jr_daily_usage
        claim_committed = asyncio.Event()
        release_claim = asyncio.Event()

        async def delayed_claim(phone, limit, day=None):
            result = await original_claim(phone, limit, day=day)
            claim_committed.set()
            await release_claim.wait()
            return result

        monkeypatch.setattr(db, "claim_jr_daily_usage", delayed_claim)
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        task = asyncio.create_task(jr.query("CANCEL-IN-CLAIM"))
        try:
            await asyncio.wait_for(claim_committed.wait(), timeout=2.0)
            assert (await db.all_jr_daily_usage()).get("10001", 0) == 1
            task.cancel()
            await asyncio.sleep(0)
            release_claim.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release_claim.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        client.send_message.assert_not_awaited()
        assert (await db.all_jr_daily_usage()).get("10001", 0) == 0
        assert (await db.get_account_meta("10001"))["jr_cooldown_until"] == previous_cooldown


async def test_jr_refund_across_midnight_uses_same_usage_day(tmp_path, monkeypatch):
    old_day, new_day = "2099-01-01", "2099-01-02"
    state = {"day": old_day}
    monkeypatch.setattr(jr_mod, "beijing_date", lambda: state["day"])
    monkeypatch.setattr(db_mod, "beijing_date", lambda: state["day"])
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        previous_cooldown = time.time() - 30.0
        await db.set_jr_cooldown("10001", previous_cooldown)
        assert await db.inc_jr_daily_usage("10001", day=new_day) == 1
        original_set = db.set_jr_cooldown

        async def cross_midnight_then_fail(phone, until_at, **kwargs):
            await original_set(phone, until_at, **kwargs)
            state["day"] = new_day
            raise RuntimeError("after midnight before dispatch")

        monkeypatch.setattr(db, "set_jr_cooldown", cross_midnight_then_fail)
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])

        res = await jr.query("MIDNIGHT-REFUND")

        assert not res.ok and res.kind == "error"
        client.send_message.assert_not_awaited()
        assert (await db.all_jr_daily_usage(old_day)).get("10001", 0) == 0
        assert await db.all_jr_daily_usage(new_day) == {"10001": 1}
        assert (await db.get_account_meta("10001"))["jr_cooldown_until"] == previous_cooldown


async def test_jr_preverify_cancel_after_claim_refunds_and_restores_cooldown(tmp_path, monkeypatch):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        previous_cooldown = time.time() - 30.0
        await db.set_jr_cooldown("10001", previous_cooldown)
        original_set = db.set_jr_cooldown
        cooldown_written = asyncio.Event()

        async def commit_then_block(phone, until_at, **kwargs):
            await original_set(phone, until_at, **kwargs)
            cooldown_written.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(db, "set_jr_cooldown", commit_then_block)
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        acc = _account("10001", client, tmp_path)
        jr = _service(cfg, db, [acc])
        task = asyncio.create_task(jr.preverify_account(acc))
        try:
            await asyncio.wait_for(cooldown_written.wait(), timeout=2.0)
            assert (await db.all_jr_daily_usage()).get("10001", 0) == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        client.send_message.assert_not_awaited()
        assert (await db.all_jr_daily_usage()).get("10001", 0) == 0
        meta = await db.get_account_meta("10001")
        assert meta["jr_cooldown_until"] == previous_cooldown
        assert meta["jr_preverify_date"] == ""


async def test_jr_preverify_exception_after_claim_refunds_and_restores_cooldown(
    tmp_path, monkeypatch
):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        previous_cooldown = time.time() - 30.0
        await db.set_jr_cooldown("10001", previous_cooldown)
        original_set = db.set_jr_cooldown

        async def commit_then_fail(phone, until_at, **kwargs):
            await original_set(phone, until_at, **kwargs)
            raise RuntimeError("preverify before dispatch")

        monkeypatch.setattr(db, "set_jr_cooldown", commit_then_fail)
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        acc = _account("10001", client, tmp_path)
        jr = _service(cfg, db, [acc])

        res = await jr.preverify_account(acc)

        assert res.status == "failed" and "RuntimeError" in res.reason
        client.send_message.assert_not_awaited()
        assert (await db.all_jr_daily_usage()).get("10001", 0) == 0
        meta = await db.get_account_meta("10001")
        assert meta["jr_cooldown_until"] == previous_cooldown
        assert meta["jr_preverify_date"] == ""


async def test_jr_preverify_full_free_account_skips_before_rpc_slot(tmp_path):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        today = beijing_date()
        for _ in range(JR_FREE_DAILY_LIMIT):
            assert await db.claim_jr_daily_usage("10001", JR_FREE_DAILY_LIMIT, day=today) is not None
        before_meta = await db.get_account_meta("10001")
        client = _client(_msg(2, "🔍共1条信息\n姓名：不应提交"))
        acc = _account("10001", client, tmp_path)
        jr = _service(cfg, db, [acc])
        gate = _ForbiddenSemaphore()
        jr.pool.rpc_sem = gate

        res = await jr.preverify_account(acc)

        assert res.status == "skipped" and "额度" in res.reason
        assert not gate.entered
        client.send_message.assert_not_awaited()
        client.get_messages.assert_not_awaited()
        assert await db.all_jr_daily_usage(today) == {"10001": JR_FREE_DAILY_LIMIT}
        meta = await db.get_account_meta("10001")
        assert meta["jr_preverify_date"] == ""
        assert meta["jr_cooldown_until"] == before_meta["jr_cooldown_until"]


async def test_jr_preverify_crossing_midnight_while_waiting_for_slot_marks_new_day(
    tmp_path, monkeypatch
):
    old_day, new_day = "2099-01-01", "2099-01-02"
    state = {"day": old_day}
    monkeypatch.setattr(jr_mod, "beijing_date", lambda: state["day"])
    monkeypatch.setattr(db_mod, "beijing_date", lambda: state["day"])
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "free")
        client = _client(_msg(2, "抱歉，未找到相关信息。"))
        acc = _account("10001", client, tmp_path)
        jr = _service(cfg, db, [acc])
        gate = _BlockingSemaphore()
        jr.pool.rpc_sem = gate

        task = asyncio.create_task(jr.preverify_account(acc))
        try:
            await asyncio.wait_for(gate.waiting.wait(), timeout=2.0)
            state["day"] = new_day
            gate.allow.set()
            res = await asyncio.wait_for(task, timeout=2.0)
        finally:
            gate.allow.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert res.status == "already_ok"
        assert await db.all_jr_daily_usage(new_day) == {"10001": 1}
        assert await db.all_jr_daily_usage(old_day) == {}
        meta = await db.get_account_meta("10001")
        assert meta["jr_preverify_date"] == new_day


async def test_jr_reset_blocks_stale_member_write_from_direct_document(tmp_path, monkeypatch):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "member")
        client = _client(_msg(2, "🔍共1条信息\n会员导出正文", document=object(), file_name="export.txt"))
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        entered = asyncio.Event()
        release = asyncio.Event()
        doc_path = tmp_path / "direct-export.bin"

        async def delayed_download(client_arg, msg):
            entered.set()
            await release.wait()
            doc_path.write_bytes(b"exported member data")
            return doc_path, "export.txt"

        monkeypatch.setattr(jr, "_download_document", delayed_download)
        task = asyncio.create_task(jr.query("RESET-DURING-DIRECT-DOCUMENT"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert await db.reset_jr_membership(["10001"]) == 1
            reset_meta = await db.get_account_meta("10001")
            assert reset_meta["jr_membership"] == "unknown"
            assert reset_meta["jr_membership_epoch"] == 1
            release.set()
            res = await asyncio.wait_for(task, timeout=2.0)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert res.ok and res.kind == "file"
        assert res.file_path == str(doc_path)
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "unknown"
        assert meta["jr_membership_epoch"] == 1
        assert meta["jr_membership_checked_at"] == 0.0


async def test_jr_reset_blocks_stale_free_write_from_export_callback_feedback(tmp_path):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "unknown")
        reply = _msg(
            2,
            "🔍共1条信息\n免费号分页正文",
            buttons=[[SimpleNamespace(text="导出数据")]],
        )
        clicked = asyncio.Event()
        release = asyncio.Event()

        async def click_export(row, col):
            clicked.set()
            await release.wait()
            return SimpleNamespace(message="免费用户暂不支持导出")

        reply.click = AsyncMock(side_effect=click_export)
        client = _client(reply)
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        task = asyncio.create_task(jr.query("RESET-DURING-EXPORT-CALLBACK-FREE"))
        try:
            await asyncio.wait_for(clicked.wait(), timeout=2.0)
            assert await db.reset_jr_membership(["10001"]) == 1
            release.set()
            res = await asyncio.wait_for(task, timeout=2.0)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert res.ok and res.kind == "text" and "免费号分页正文" in res.text
        reply.click.assert_awaited_once()
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "unknown"
        assert meta["jr_membership_epoch"] == 1
        assert meta["jr_membership_checked_at"] == 0.0


async def test_jr_reset_blocks_stale_free_write_from_export_reply_feedback(tmp_path):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "unknown")
        reply = _msg(
            2,
            "🔍共1条信息\n免费号分页正文",
            buttons=[[SimpleNamespace(text="导出数据")]],
        )
        free_reply = _msg(3, "免费用户暂不支持导出，请充值后再使用")
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def get_messages(peer, **kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                return [reply]
            entered.set()
            await release.wait()
            return [free_reply]

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "query", out=True)),
            get_messages=AsyncMock(side_effect=get_messages),
        )
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        task = asyncio.create_task(jr.query("RESET-DURING-EXPORT-REPLY-FREE"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert await db.reset_jr_membership(["10001"]) == 1
            release.set()
            res = await asyncio.wait_for(task, timeout=2.0)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert res.ok and res.kind == "text" and "免费号分页正文" in res.text
        reply.click.assert_awaited_once()
        assert calls >= 3
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "unknown"
        assert meta["jr_membership_epoch"] == 1
        assert meta["jr_membership_checked_at"] == 0.0


async def test_jr_reset_blocks_stale_member_write_after_export_document_download(
    tmp_path, monkeypatch
):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "member")
        reply = _msg(
            2,
            "🔍共1条信息\n会员导出按钮",
            buttons=[[SimpleNamespace(text="导出数据")]],
        )
        export_doc = _msg(3, "", document=object(), file_name="export.txt")
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "query", out=True)),
            get_messages=AsyncMock(side_effect=[[reply], [reply], [export_doc]]),
        )
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        entered = asyncio.Event()
        release = asyncio.Event()
        doc_path = tmp_path / "export-after-click.bin"

        async def delayed_download(client_arg, msg):
            entered.set()
            await release.wait()
            doc_path.write_bytes(b"exported member data")
            return doc_path, "export.txt"

        monkeypatch.setattr(jr, "_download_document", delayed_download)
        task = asyncio.create_task(jr.query("RESET-DURING-EXPORT-DOCUMENT-DOWNLOAD"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            assert await db.reset_jr_membership(["10001"]) == 1
            release.set()
            res = await asyncio.wait_for(task, timeout=2.0)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert res.ok and res.kind == "file"
        assert res.file_path == str(doc_path)
        reply.click.assert_awaited_once()
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "unknown"
        assert meta["jr_membership_epoch"] == 1
        assert meta["jr_membership_checked_at"] == 0.0


async def test_jr_reset_during_pagination_after_free_feedback_is_not_overwritten(tmp_path):
    async with _opened(tmp_path) as (cfg, db):
        await db.set_jr_membership("10001", "unknown")
        page1 = _msg(
            2,
            "🔍共2条信息 (1/2)\n第一条",
            buttons=[[SimpleNamespace(text="导出数据"), SimpleNamespace(text="下一页")]],
        )
        page2 = _msg(2, "🔍共2条信息 (2/2)\n第二条")
        page2.edit_date = "t2"
        entered = asyncio.Event()
        release = asyncio.Event()

        async def click_button(row, col):
            if col == 0:
                return SimpleNamespace(message="免费用户暂不支持导出")
            assert col == 1
            return SimpleNamespace(message="")

        page1.click = AsyncMock(side_effect=click_button)

        async def get_messages(peer, **kwargs):
            if "ids" in kwargs:
                entered.set()
                await release.wait()
                return page2
            return [page1]

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "query", out=True)),
            get_messages=AsyncMock(side_effect=get_messages),
        )
        jr = _service(cfg, db, [_account("10001", client, tmp_path)])
        task = asyncio.create_task(jr.query("RESET-DURING-PAGINATION"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            before_reset = await db.get_account_meta("10001")
            assert before_reset["jr_membership"] == "free"
            assert before_reset["jr_membership_epoch"] == 0
            assert await db.reset_jr_membership(["10001"]) == 1
            release.set()
            res = await asyncio.wait_for(task, timeout=2.0)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert res.ok and res.kind == "file"
        assert res.partial is False
        page1.click.assert_awaited()
        assert page1.click.await_count == 2
        meta = await db.get_account_meta("10001")
        assert meta["jr_membership"] == "unknown"
        assert meta["jr_membership_epoch"] == 1
        assert meta["jr_membership_checked_at"] == 0.0
