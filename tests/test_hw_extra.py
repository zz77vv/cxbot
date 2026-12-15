"""HW 短期缓存、回复提取分类与结构化查询日志的快速隔离回归测试。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import Config
from bot.db import CachedResult, Database, make_cache_key
from bot.hw import HWService, extract_hw_text, is_hw_insufficient
from bot.userbots import Account, AccountState, UserbotPool

RESULT_TEXT = "查询结果\n姓名：张三\n消耗 2 盒能"
FRESH_TEXT = "查询结果\n姓名：新鲜结果\n消耗 3 盒能"


def _cfg(tmp_path: Path, *, hw_cache_ttl: int = 120) -> Config:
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
        hw_cache_ttl=hw_cache_ttl,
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


def _client(reply_text=RESULT_TEXT, *, send_side_effect=None):
    sent = _msg(10, "q", out=True)
    reply = _msg(11, reply_text, reply_to=10)
    send_message = (
        AsyncMock(return_value=sent)
        if send_side_effect is None
        else AsyncMock(side_effect=send_side_effect)
    )
    return SimpleNamespace(
        is_connected=lambda: True,
        send_message=send_message,
        get_messages=AsyncMock(return_value=[reply]),
    )


@asynccontextmanager
async def _hw_service(tmp_path: Path, *, hw_cache_ttl: int = 120, client=None):
    cfg = _cfg(tmp_path, hw_cache_ttl=hw_cache_ttl)
    db = await Database(cfg.database).open()
    try:
        upstream = client if client is not None else _client()
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account(
            "10001", tmp_path / "1.session", upstream, AccountState.ONLINE
        )
        yield cfg, db, HWService(cfg, pool, db=db), upstream
    finally:
        await db.close()


def _gated_client(*, first_fails: bool = False, reply_text: str = RESULT_TEXT):
    """首个上游发送等待 release；之后（含重试）立即可用。"""
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def send_message(username, text):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            if first_fails:
                raise RuntimeError("upstream failure")
        return _msg(10, "q", out=True)

    client = SimpleNamespace(
        is_connected=lambda: True,
        send_message=AsyncMock(side_effect=send_message),
        get_messages=AsyncMock(
            return_value=[_msg(11, reply_text, reply_to=10)]
        ),
    )
    return client, started, release


class _JoinTracker:
    def __init__(self):
        self.count = 0
        self._waiters: list[tuple[int, asyncio.Future]] = []

    def mark(self) -> None:
        self.count += 1
        for needed, future in self._waiters:
            if self.count >= needed and not future.done():
                future.set_result(None)

    async def wait(self, count: int = 1, timeout: float = 1.0) -> None:
        if self.count >= count:
            return
        future = asyncio.get_running_loop().create_future()
        item = (count, future)
        self._waiters.append(item)
        try:
            await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._waiters.remove(item)


def _track_joins(hw, monkeypatch) -> _JoinTracker:
    """标记等待者已进入同键共享分支，避免测试依赖固定 sleep。"""
    tracker = _JoinTracker()
    original = hw._wait_inflight

    async def tracked(future, trace):
        tracker.mark()
        return await original(future, trace)

    monkeypatch.setattr(hw, "_wait_inflight", tracked)
    return tracker


def _done_lines(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "bot.query"
        and record.getMessage().startswith("query_done ")
    ]


def _kv(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


async def test_short_cache_hit_skips_upstream(tmp_path):
    query = "短期缓存命中隔离查询"
    async with _hw_service(tmp_path) as (_, db, hw, client):
        first = await hw.query(query)
        second = await hw.query(query)

        assert first.ok and first.kind == "text" and not first.from_cache
        assert first.text == RESULT_TEXT
        assert second.ok and second.kind == "text" and second.from_cache
        assert second.text == RESULT_TEXT
        assert client.send_message.await_count == 1
        assert client.get_messages.await_count == 1
        assert await db.get_cache(make_cache_key("hw", query)) == CachedResult(
            "text", text=RESULT_TEXT
        )


async def test_ttl_zero_bypasses_cache_reads_and_does_not_write(tmp_path):
    query = "TTL为零查询"
    stale = "旧缓存正文不应被使用"
    async with _hw_service(tmp_path, hw_cache_ttl=0) as (_, db, hw, client):
        key = make_cache_key("hw", query)
        await db.set_cache(key, CachedResult("text", text=stale), 120)

        first = await hw.query(query)
        second = await hw.query(query)

        for result in (first, second):
            assert result.ok and result.kind == "text"
            assert not result.from_cache
            assert result.text == RESULT_TEXT
            assert stale not in result.text
        assert client.send_message.await_count == 2
        # TTL=0 关闭缓存：既不读取旧条目，也不写入/覆盖旧条目。
        cached = await db.get_cache(key)
        assert cached is not None and cached.text == stale


async def test_expired_cache_refetches_and_overwrites_entry(tmp_path):
    query = "过期缓存回源查询"
    stale = "过期缓存正文"
    async with _hw_service(tmp_path) as (_, db, hw, client):
        key = make_cache_key("hw", query)
        await db.set_cache(key, CachedResult("text", text=stale), -1)

        refreshed = await hw.query(query)

        assert refreshed.ok and refreshed.kind == "text" and not refreshed.from_cache
        assert refreshed.text == RESULT_TEXT and stale not in refreshed.text
        assert client.send_message.await_count == 1
        assert await db.get_cache(key) == CachedResult("text", text=RESULT_TEXT)

        # 覆盖后的条目按新的 TTL 生效，可直接命中而不再回源。
        hit = await hw.query(query)
        assert hit.ok and hit.from_cache and hit.text == RESULT_TEXT
        assert client.send_message.await_count == 1


async def test_failed_result_is_not_cached(tmp_path):
    query = "失败结果不入缓存"
    client = _client(send_side_effect=[RuntimeError("upstream temporarily down"), _msg(10, "q", out=True)])
    async with _hw_service(tmp_path, client=client) as (_, db, hw, upstream):
        key = make_cache_key("hw", query)

        failed = await hw.query(query)

        assert not failed.ok and failed.kind == "error"
        assert failed.reason == "查询异常(RuntimeError)。"
        assert upstream.send_message.await_count == 1
        assert await db.get_cache(key) is None

        # 失败未污染缓存：再次查询必须真实回源并得到成功结果。
        recovered = await hw.query(query)
        assert recovered.ok and recovered.kind == "text" and not recovered.from_cache
        assert recovered.text == RESULT_TEXT
        assert upstream.send_message.await_count == 2
        assert await db.get_cache(key) == CachedResult("text", text=RESULT_TEXT)


async def test_missing_cached_file_falls_back_and_replaces_entry(tmp_path):
    query = "缓存文件缺失回源"
    async with _hw_service(tmp_path) as (cfg, db, hw, client):
        key = make_cache_key("hw", query)
        missing = cfg.cache_dir / "gone" / "deleted.txt"
        await db.set_cache(
            key,
            CachedResult("file", file_path=str(missing), file_name="deleted.txt"),
            120,
        )
        # 确认数据库里确实有过未过期的文件缓存条目，只是磁盘文件不存在。
        assert await db.get_cache(key) is not None
        assert not missing.exists()

        result = await hw.query(query)

        assert result.ok and result.kind == "text" and not result.from_cache
        assert result.text == RESULT_TEXT and result.file_path is None
        assert client.send_message.await_count == 1
        assert await db.get_cache(key) == CachedResult("text", text=RESULT_TEXT)


@pytest.mark.parametrize(
    "text",
    [
        "数据查询中\n请稍候",
        "查询结果\n正在查询中\n消耗 0 盒能",
        "查询结果\n快捷查询完成\n请点击导出",
        "查询结果\n安全验证\n请完成验证",
        "查询结果\n请先验证\n验证后查看结果",
        "查询结果\n请输入验证码\n验证码已发送",
        "核武器查询帮助\n发送 /cx 姓名 进行查询\n使用说明：按提示操作",
        "查询结果\n使用帮助：请发送 /cx 姓名 进行查询",
        "查询结果\n❌ 盒能不足，请充值\n消耗 0 盒能",
        "查询结果\n⚠️ 余额不足！\n消耗 0 盒能",
        "查询结果\n积分不足：请充值\n消耗 0 盒能",
    ],
)
def test_extract_hw_text_rejects_status_help_and_insufficient(text):
    assert extract_hw_text(SimpleNamespace(text=text, media=None)) == ""


def test_extract_hw_text_rejects_help_that_mentions_charge():
    text = "核武器使用帮助\n发送 /cx 姓名 进行查询\n每次查询消耗 10 盒能"
    msg = SimpleNamespace(text=text, media=None)

    assert extract_hw_text(msg) == ""


@pytest.mark.parametrize(
    "marker",
    [
        "使用帮助",
        "操作说明",
        "查询方式",
        "发送 /cx",
        "发送/cx",
        "支持多行",
        "查询示例",
        "使用示例",
    ],
)
def test_extract_hw_text_rejects_help_markers_before_result_matching(marker):
    text = f"查询结果\n{marker}：具体步骤见下\n每次查询消耗 10 盒能"
    assert extract_hw_text(SimpleNamespace(text=text, media=None)) == ""


def test_extract_hw_text_rejects_plain_help_headline_with_charge():
    text = "核武器帮助\n按提示提交查询\n每次查询消耗 10 盒能"
    assert extract_hw_text(SimpleNamespace(text=text, media=None)) == ""


def test_extract_hw_text_keeps_normal_result_containing_marker_like_words():
    text = "查询结果\n姓名：示例用户\n备注：帮助核对信息\n消耗 2 盒能"
    assert extract_hw_text(SimpleNamespace(text=text, media=None)) == text


def test_account_balance_insufficient_with_charge_is_not_a_result():
    text = "查询结果\n账户余额不足，请充值\n消耗 0 盒能"
    msg = SimpleNamespace(text=text, media=None)

    assert is_hw_insufficient(msg) is True
    assert extract_hw_text(msg) == ""


def test_extract_hw_text_keeps_real_result_distinct_from_low_balance():
    result = "查询结果\n姓名：张三\n余额：10\n积分：50\n消耗 2 盒能"
    low = "查询结果\n❌ 余额不足，请充值\n消耗 0 盒能"

    assert extract_hw_text(SimpleNamespace(text=result, media=None)) == result
    assert is_hw_insufficient(SimpleNamespace(text=result, media=None)) is False
    assert is_hw_insufficient(SimpleNamespace(text=low, media=None)) is True
    assert extract_hw_text(SimpleNamespace(text=low, media=None)) == ""


@pytest.mark.parametrize(
    "text",
    [
        "盒能不足",
        "❌ 余额不足",
        "⚠️ 余额不足，请充值",
        "💰 盒能不足：请充值",
        "💲 积分不足！",
        "查询结果\n❌ 余额不足\n消耗 0 盒能",
    ],
)
def test_is_hw_insufficient_matches_low_balance_notices(text):
    assert is_hw_insufficient(SimpleNamespace(text=text)) is True


@pytest.mark.parametrize(
    "text",
    [
        "账户余额不足，请充值",
        "当前盒能不足：请充值",
        "您的积分不足！",
        "账户 余额不足",
        "❌ 当前  余额不足，请充值",
        "您的  盒能不足。",
        "当前账户余额不足",
    ],
)
def test_is_hw_insufficient_matches_prefixed_low_balance_notices(text):
    assert is_hw_insufficient(SimpleNamespace(text=text)) is True


@pytest.mark.parametrize(
    "text",
    [
        "查询结果\n姓名：张三\n余额：10\n积分：50",
        "查询结果\n可用积分：100\n盒能：50",
        "查询结果\n余额充足，无需充值",
        "查询结果\n说明：余额不足",
        "查询结果\n备注：盒能不足，仅供说明",
        "查询结果\n余额不足部分已另行处理",
    ],
)
def test_is_hw_insufficient_does_not_match_normal_results(text):
    assert is_hw_insufficient(SimpleNamespace(text=text)) is False


async def test_query_log_success_emits_once_and_redacts_bodies(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="bot.query")
    query = "绝密查询 张三 110101199001011234"
    result_body = "查询结果\n姓名：绝密结果正文ABC\n消耗 2 盒能"
    request_id = "abcdef123456"
    async with _hw_service(tmp_path, client=_client(result_body)) as (_, _, hw, client):
        result = await hw.query(query, request_id=request_id)

        assert result.ok and result.kind == "text" and result.text == result_body
        assert client.send_message.await_count == 1

    lines = _done_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    meta = _kv(line)
    assert meta["kind"] == "hw"
    assert meta["request_id"] == request_id
    assert len(meta["qhash"]) == 16
    int(meta["qhash"], 16)
    assert meta["cache_hit"] == "false"
    assert meta["account_tail"] == "0001"
    assert meta["path"] == "text"
    assert meta["attempts"] == "1"
    assert meta["result_kind"] == "text"
    assert meta["result_bytes"] == str(len(result_body.encode("utf-8")))
    assert meta["error"] == "-"
    assert int(meta["duration_ms"]) >= 0

    query_messages = [r.getMessage() for r in caplog.records if r.name == "bot.query"]
    assert len(query_messages) == 1
    for secret in (query, "绝密结果正文ABC", "110101199001011234"):
        assert secret not in line


@pytest.mark.parametrize(
    ("mode", "expected_error", "expected_exc"),
    [
        ("cancel", "cancelled", asyncio.CancelledError),
        ("exception", "exception:ValueError", ValueError),
    ],
)
async def test_query_log_cancel_and_exception_emit_once_and_redact_bodies(
    tmp_path, caplog, monkeypatch, mode, expected_error, expected_exc
):
    caplog.set_level(logging.INFO, logger="bot.query")
    query = "绝密失败查询 110101199001011234"
    secret = "绝密异常结果正文XYZ"
    request_id = "0123456789ab"
    cfg = _cfg(tmp_path)
    hw = HWService(cfg, pool=None, db=None)

    async def exploding_entry(text, *, trace, on_progress=None):
        assert text == query
        if mode == "cancel":
            raise asyncio.CancelledError()
        raise ValueError(secret)

    monkeypatch.setattr(hw, "_query_entry", exploding_entry)

    with pytest.raises(expected_exc):
        await hw.query(query, request_id=request_id)

    lines = _done_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    meta = _kv(line)
    assert meta["kind"] == "hw"
    assert meta["request_id"] == request_id
    assert len(meta["qhash"]) == 16
    int(meta["qhash"], 16)
    assert meta["cache_hit"] == "false"
    assert meta["account_tail"] == "-"
    assert meta["path"] == "failed"
    assert meta["attempts"] == "0"
    assert meta["result_kind"] == "error"
    assert meta["result_bytes"] == "0"
    assert meta["error"] == expected_error
    assert int(meta["duration_ms"]) >= 0

    query_messages = [r.getMessage() for r in caplog.records if r.name == "bot.query"]
    assert len(query_messages) == 1
    for hidden in (query, secret, "110101199001011234"):
        assert hidden not in line


async def test_same_key_concurrent_queries_coalesce_to_one_upstream_call(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="bot.query")
    query = "同键 并发 Query"
    variant = "  同键   并发   query  "
    assert make_cache_key("hw", query) == make_cache_key("hw", variant)
    client, started, release = _gated_client()
    async with _hw_service(tmp_path, client=client) as (_, db, hw, upstream):
        joined = _track_joins(hw, monkeypatch)
        leader = asyncio.create_task(hw.query(query, request_id="100000000001"))
        await asyncio.wait_for(started.wait(), timeout=1)
        waiter = asyncio.create_task(hw.query(variant, request_id="100000000002"))
        await asyncio.wait_for(joined.wait(), timeout=1)

        assert not leader.done() and not waiter.done()
        assert upstream.send_message.await_count == 1

        release.set()
        first, second = await asyncio.wait_for(
            asyncio.gather(leader, waiter), timeout=1
        )

        assert first.ok and first.kind == "text" and first.text == RESULT_TEXT
        assert second.ok and second.kind == "text" and second.text == RESULT_TEXT
        # 在途合并复用首查结果，不是落库后的缓存命中。
        assert not first.from_cache and not second.from_cache
        assert second == first
        assert upstream.send_message.await_count == 1
        assert upstream.get_messages.await_count == 1
        assert await db.get_cache(make_cache_key("hw", query)) == CachedResult(
            "text", text=RESULT_TEXT
        )

        lines = _done_lines(caplog)
        assert len(lines) == 2
        by_request = {_kv(line)["request_id"]: _kv(line) for line in lines}
        assert by_request["100000000001"]["path"] == "text"
        assert by_request["100000000001"]["result_kind"] == "text"
        assert by_request["100000000002"]["path"] == "coalesced"
        assert by_request["100000000002"]["result_kind"] == "text"
        assert by_request["100000000002"]["cache_hit"] == "false"
        assert by_request["100000000002"]["account_tail"] == "-"
        assert by_request["100000000002"]["attempts"] == "0"

        # 完成后仍走正常短缓存命中，不重复上游。
        hit = await asyncio.wait_for(hw.query(query), timeout=1)
        assert hit.ok and hit.from_cache and hit.text == RESULT_TEXT
        assert upstream.send_message.await_count == 1


async def test_same_key_shared_failure_wakes_waiter_and_cleans_up(
    tmp_path, monkeypatch
):
    query = "同键 并发失败"
    client, started, release = _gated_client(first_fails=True)
    async with _hw_service(tmp_path, client=client) as (_, db, hw, upstream):
        joined = _track_joins(hw, monkeypatch)
        leader = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(started.wait(), timeout=1)
        waiter = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(joined.wait(), timeout=1)
        release.set()

        first, second = await asyncio.wait_for(
            asyncio.gather(leader, waiter), timeout=1
        )

        for result in (first, second):
            assert not result.ok and result.kind == "error"
            assert result.reason == "查询异常(RuntimeError)。"
        assert upstream.send_message.await_count == 1
        assert await db.get_cache(make_cache_key("hw", query)) is None

        # 失败不会留下悬挂的在途登记：后续同键可重新发起并成功。
        retry = await asyncio.wait_for(hw.query(query), timeout=1)
        assert retry.ok and retry.kind == "text" and retry.text == RESULT_TEXT
        assert not retry.from_cache
        assert upstream.send_message.await_count == 2


async def test_leader_cancellation_wakes_waiter_with_error_and_cleans_up(
    tmp_path, monkeypatch
):
    query = "同键 首查取消"
    client, started, release = _gated_client()
    async with _hw_service(tmp_path, client=client) as (_, _, hw, upstream):
        joined = _track_joins(hw, monkeypatch)
        leader = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(started.wait(), timeout=1)
        waiter = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(joined.wait(), timeout=1)

        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(leader, timeout=1)

        result = await asyncio.wait_for(waiter, timeout=1)
        assert not result.ok and result.kind == "error"
        assert "取消" in result.reason
        assert upstream.send_message.await_count == 1

        # 取消后登记已清理：重试会新开共享查询，而不是继续等已取消的首查。
        retry = await asyncio.wait_for(hw.query(query), timeout=1)
        assert retry.ok and retry.kind == "text" and retry.text == RESULT_TEXT
        assert not retry.from_cache
        assert upstream.send_message.await_count == 2


async def test_leader_cancelled_while_cache_store_blocked_allows_new_leader(
    tmp_path, monkeypatch
):
    query = "同键 写缓存阻塞取消"
    client = _client()
    async with _hw_service(tmp_path, client=client) as (_, db, hw, upstream):
        original_store = hw._store_cached
        store_started = asyncio.Event()
        store_cancelled = asyncio.Event()
        never = asyncio.Event()
        store_calls = 0

        async def gated_store(key, result):
            nonlocal store_calls
            store_calls += 1
            if store_calls == 1:
                store_started.set()
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    store_cancelled.set()
                    raise
            await original_store(key, result)

        monkeypatch.setattr(hw, "_store_cached", gated_store)
        joins = _track_joins(hw, monkeypatch)
        key = make_cache_key("hw", query)
        leader = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(store_started.wait(), timeout=1)

        waiter = asyncio.create_task(hw.query(query))
        await joins.wait(1)
        assert upstream.send_message.await_count == 1
        assert upstream.get_messages.await_count == 1
        assert await db.get_cache(key) is None
        assert hw.is_busy

        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(leader, timeout=1)
        await asyncio.wait_for(store_cancelled.wait(), timeout=1)

        result = await asyncio.wait_for(waiter, timeout=1)
        assert not result.ok and result.kind == "error"
        assert "取消" in result.reason
        assert await db.get_cache(key) is None
        assert not hw.is_busy

        retry = await asyncio.wait_for(hw.query(query), timeout=1)
        assert retry.ok and retry.kind == "text" and retry.text == RESULT_TEXT
        assert not retry.from_cache
        assert upstream.send_message.await_count == 2
        assert store_calls == 2
        assert await db.get_cache(key) == CachedResult("text", text=RESULT_TEXT)


async def test_leader_cancelled_after_cache_commit_wakes_waiter_without_hang(
    tmp_path, monkeypatch
):
    query = "同键 写缓存成功后取消"
    client = _client()
    async with _hw_service(tmp_path, client=client) as (_, db, hw, upstream):
        original_store = hw._store_cached
        before_commit = asyncio.Event()
        allow_commit = asyncio.Event()
        committed = asyncio.Event()
        never = asyncio.Event()
        store_calls = 0

        async def committed_then_blocked_store(key, result):
            nonlocal store_calls
            store_calls += 1
            if store_calls == 1:
                before_commit.set()
                await allow_commit.wait()
            await original_store(key, result)
            if store_calls == 1:
                committed.set()
                await never.wait()

        monkeypatch.setattr(hw, "_store_cached", committed_then_blocked_store)
        joins = _track_joins(hw, monkeypatch)
        key = make_cache_key("hw", query)
        leader = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(before_commit.wait(), timeout=1)

        waiter = asyncio.create_task(hw.query(query))
        await joins.wait(1)
        allow_commit.set()
        await asyncio.wait_for(committed.wait(), timeout=1)
        # 写入已真实提交；此时取消首查，等待者必须及时收到明确取消错误。
        assert await db.get_cache(key) == CachedResult("text", text=RESULT_TEXT)
        assert hw.is_busy

        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(leader, timeout=1)

        result = await asyncio.wait_for(waiter, timeout=1)
        assert not result.ok and result.kind == "error"
        assert "取消" in result.reason
        assert not hw.is_busy
        assert leader.cancelled()

        # 写入已成功保留，后续首查可直接命中缓存，无需重复上游。
        retry = await asyncio.wait_for(hw.query(query), timeout=1)
        assert retry.ok and retry.from_cache and retry.text == RESULT_TEXT
        assert upstream.send_message.await_count == 1
        assert await db.get_cache(key) == CachedResult("text", text=RESULT_TEXT)


async def test_cancelled_waiter_preserves_future_and_other_waiter(
    tmp_path, monkeypatch
):
    query = "同键 等待者取消"
    client, started, release = _gated_client()
    async with _hw_service(tmp_path, client=client) as (_, _, hw, upstream):
        joins = _track_joins(hw, monkeypatch)
        leader = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(started.wait(), timeout=1)
        cancelled = asyncio.create_task(hw.query(query))
        await joins.wait(1)
        pending = hw._inflight_future
        assert pending is not None and not pending.done()
        survivor = asyncio.create_task(hw.query(query))
        await joins.wait(2)

        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled, timeout=1)

        assert not pending.cancelled() and not pending.done()
        assert not leader.done()
        assert not survivor.done()
        assert upstream.send_message.await_count == 1
        release.set()
        first, second = await asyncio.wait_for(
            asyncio.gather(leader, survivor), timeout=1
        )
        for result in (first, second):
            assert result.ok and result.kind == "text"
            assert result.text == RESULT_TEXT and not result.from_cache
        assert pending.done() and not pending.cancelled()
        assert upstream.send_message.await_count == 1
        assert upstream.get_messages.await_count == 1


async def test_timed_out_waiter_preserves_future_and_other_waiter_succeeds(
    tmp_path, monkeypatch
):
    import bot.hw as hw_mod

    monkeypatch.setattr(hw_mod, "BUSY_WAIT_TIMEOUT", 0.12)
    query = "同键 等待超时"
    client, started, release = _gated_client()
    async with _hw_service(tmp_path, client=client) as (_, _, hw, upstream):
        joins = _track_joins(hw, monkeypatch)
        leader = asyncio.create_task(hw.query(query))
        await asyncio.wait_for(started.wait(), timeout=1)
        timed_out = asyncio.create_task(hw.query(query))
        await joins.wait(1)
        pending = hw._inflight_future
        assert pending is not None and not pending.done()

        result = await asyncio.wait_for(timed_out, timeout=1)
        assert not result.ok and result.kind == "error"
        assert "超时" in result.reason
        assert upstream.send_message.await_count == 1
        assert not leader.done()
        assert not pending.cancelled() and not pending.done()

        # 超时者退出后，后加入的正常等待者仍可复用同一个底层 Future。
        survivor = asyncio.create_task(hw.query(query))
        await joins.wait(2)
        assert not survivor.done()

        release.set()
        first, second = await asyncio.wait_for(
            asyncio.gather(leader, survivor), timeout=1
        )
        for shared in (first, second):
            assert shared.ok and shared.kind == "text"
            assert shared.text == RESULT_TEXT and not shared.from_cache
        assert pending.done() and not pending.cancelled()
        assert upstream.send_message.await_count == 1


async def test_different_key_stays_busy_while_cache_hit_bypasses_inflight(
    tmp_path, monkeypatch
):
    cached_query = "已缓存 的 查询"
    slow_query = "正在执行 的 查询"
    other_query = "不同键 未缓存 查询"
    cached_text = "查询结果\n姓名：缓存结果\n消耗 1 盒能"
    client, started, release = _gated_client()
    async with _hw_service(tmp_path, client=client) as (_, db, hw, upstream):
        await db.set_cache(
            make_cache_key("hw", cached_query),
            CachedResult("text", text=cached_text),
            120,
        )
        leader = asyncio.create_task(hw.query(slow_query))
        await asyncio.wait_for(started.wait(), timeout=1)

        busy = await asyncio.wait_for(hw.query(other_query), timeout=1)
        assert not busy.ok and busy.kind == "error"
        assert busy.reason == "已有核武器查询进行中，请稍候。"
        assert upstream.send_message.await_count == 1

        hit = await asyncio.wait_for(hw.query(cached_query), timeout=1)
        assert hit.ok and hit.from_cache and hit.text == cached_text
        assert upstream.send_message.await_count == 1
        assert not leader.done()

        release.set()
        result = await asyncio.wait_for(leader, timeout=1)
        assert result.ok and result.kind == "text" and result.text == RESULT_TEXT
        assert upstream.send_message.await_count == 1

        retry = await asyncio.wait_for(hw.query(other_query), timeout=1)
        assert retry.ok and retry.kind == "text" and retry.text == RESULT_TEXT
        assert not retry.from_cache
        assert upstream.send_message.await_count == 2
