"""通过注册后的 /hw 回调验证单条合并、异键 busy 与多行批量防重入。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.config import Config
from bot.db import Database
from bot.handlers import register_handlers
from bot.hw import HWService
from bot.userbots import Account, AccountState, UserbotPool

RESULT_TEXT = "查询结果\n姓名：张三\n消耗 2 盒能"


class _FakeApplication:
    """只记录 register_handlers 注册的回调，不创建真实 Telegram Bot。"""

    def __init__(self):
        self.handlers = []
        self.error_handler = None

    def add_handler(self, handler, group=0):
        self.handlers.append(handler)

    def add_error_handler(self, callback, group=0):
        self.error_handler = callback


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
        reply_timeout=5.0,
        export_timeout=5.0,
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


@asynccontextmanager
async def _hw_service(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def send_message(username, text):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
            return _msg(10, "q", out=True)

        upstream = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=send_message),
            get_messages=AsyncMock(
                return_value=[_msg(11, RESULT_TEXT, reply_to=10)]
            ),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account(
            "10001", tmp_path / "1.session", upstream, AccountState.ONLINE
        )
        yield cfg, db, HWService(cfg, pool, db=db), upstream, started, release
    finally:
        await db.close()


@asynccontextmanager
async def _track_request(kind="task", label=""):
    yield


def _fake_app(hw: HWService):
    return SimpleNamespace(
        cfg=SimpleNamespace(admin_id=100),
        hw=hw,
        accepting=True,
        pool=SimpleNamespace(stopping=False),
        track_request=_track_request,
        balances=SimpleNamespace(),
        checkins=SimpleNamespace(manual_lock=asyncio.Lock()),
        db=SimpleNamespace(),
        login=SimpleNamespace(),
        jr=SimpleNamespace(preverify_lock=asyncio.Lock(), preverify_all=AsyncMock()),
    )


def _hw_handler(app):
    application = _FakeApplication()
    register_handlers(application, app)
    for handler in application.handlers:
        callback = getattr(handler, "callback", None)
        if getattr(callback, "__name__", "") == "on_hw":
            return callback
    raise AssertionError("register_handlers 未注册 on_hw")


def _make_update(text: str):
    progress = SimpleNamespace(
        text="",
        edit_text=AsyncMock(),
        delete=AsyncMock(),
    )
    msg = SimpleNamespace(text=text, reply_text=AsyncMock(return_value=progress))
    update = SimpleNamespace(
        effective_message=msg,
        effective_chat=SimpleNamespace(id=100, type="private"),
    )
    context = SimpleNamespace(
        bot=SimpleNamespace(
            username="cxbot",
            send_message=AsyncMock(),
            send_document=AsyncMock(),
        )
    )
    return update, msg, progress, context


def _track_waiter(hw: HWService, monkeypatch) -> asyncio.Event:
    joined = asyncio.Event()
    original = hw._wait_inflight

    async def tracked(future, trace):
        joined.set()
        return await original(future, trace)

    monkeypatch.setattr(hw, "_wait_inflight", tracked)
    return joined


async def test_hw_single_entry_same_key_coalesces_at_service(tmp_path, monkeypatch):
    async with _hw_service(tmp_path) as (_, _, hw, upstream, started, release):
        app = _fake_app(hw)
        on_hw = _hw_handler(app)
        joined = _track_waiter(hw, monkeypatch)
        update1, msg1, progress1, context1 = _make_update("/hw 同键入口查询")
        update2, msg2, progress2, context2 = _make_update("/hw 同键入口查询")

        first = asyncio.create_task(on_hw(update1, context1))
        await asyncio.wait_for(started.wait(), timeout=1)
        second = asyncio.create_task(on_hw(update2, context2))
        await asyncio.wait_for(joined.wait(), timeout=1)

        # 单条入口没有被批量锁 fail-fast；第二个请求已到服务层等待共享首查。
        assert not first.done() and not second.done()
        assert upstream.send_message.await_count == 1
        assert msg2.reply_text.await_args.args[0] == "⏳ 正在查询核武器…"

        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        assert upstream.send_message.await_count == 1
        assert msg1.reply_text.await_args.args[0] == "⏳ 正在查询核武器…"
        assert msg2.reply_text.await_args.args[0] == "⏳ 正在查询核武器…"
        assert progress1.edit_text.await_args.args[0] == RESULT_TEXT
        assert progress2.edit_text.await_args.args[0] == RESULT_TEXT
        context1.bot.send_message.assert_not_awaited()
        context2.bot.send_message.assert_not_awaited()
        assert not hw.is_busy


async def test_hw_single_entry_different_key_reaches_service_busy(tmp_path):
    async with _hw_service(tmp_path) as (_, _, hw, upstream, started, release):
        app = _fake_app(hw)
        on_hw = _hw_handler(app)
        update1, msg1, progress1, context1 = _make_update("/hw 在途查询甲")
        update2, msg2, progress2, context2 = _make_update("/hw 不同键查询乙")

        first = asyncio.create_task(on_hw(update1, context1))
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(on_hw(update2, context2), timeout=1)

        # 第二请求仍先进入真实查询进度，由 HWService 返回异键 busy。
        assert msg2.reply_text.await_args.args[0] == "⏳ 正在查询核武器…"
        final = progress2.edit_text.await_args.args[0]
        assert "查询失败" in final
        assert "已有核武器查询进行中，请稍候。" in final
        assert "任务进行中" not in msg2.reply_text.await_args.args[0]
        context2.bot.send_message.assert_not_awaited()
        assert upstream.send_message.await_count == 1
        assert not first.done()

        release.set()
        await asyncio.wait_for(first, timeout=1)
        assert upstream.send_message.await_count == 1
        assert progress1.edit_text.await_args.args[0] == RESULT_TEXT
        assert not hw.is_busy


async def test_hw_batch_reentry_rejected_while_single_query_inflight(tmp_path):
    async with _hw_service(tmp_path) as (_, _, hw, upstream, started, release):
        app = _fake_app(hw)
        on_hw = _hw_handler(app)
        update1, msg1, progress1, context1 = _make_update("/hw 在途单条查询")
        update_batch, msg_batch, progress_batch, context_batch = _make_update(
            "/hw 批量甲\n批量乙"
        )

        single = asyncio.create_task(on_hw(update1, context1))
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(on_hw(update_batch, context_batch), timeout=1)

        msg_batch.reply_text.assert_awaited_once_with(
            "已有核武器查询任务进行中，请稍候。"
        )
        progress_batch.edit_text.assert_not_awaited()
        context_batch.bot.send_message.assert_not_awaited()
        assert upstream.send_message.await_count == 1
        assert not single.done()

        release.set()
        await asyncio.wait_for(single, timeout=1)
        assert progress1.edit_text.await_args.args[0] == RESULT_TEXT
        assert upstream.send_message.await_count == 1


async def test_hw_batch_reentry_rejected_while_another_batch_running(tmp_path):
    async with _hw_service(tmp_path) as (_, _, hw, upstream, started, release):
        app = _fake_app(hw)
        on_hw = _hw_handler(app)
        update1, msg1, progress1, context1 = _make_update("/hw 批一甲\n批一乙")
        update2, msg2, progress2, context2 = _make_update("/hw 批二甲\n批二乙")

        first = asyncio.create_task(on_hw(update1, context1))
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(on_hw(update2, context2), timeout=1)

        msg2.reply_text.assert_awaited_once_with(
            "已有核武器查询任务进行中，请稍候。"
        )
        progress2.edit_text.assert_not_awaited()
        context2.bot.send_message.assert_not_awaited()
        assert upstream.send_message.await_count == 1
        assert not first.done()

        release.set()
        await asyncio.wait_for(first, timeout=1)

        # 第一批两条均真实执行并投递；第二批未进入服务层。
        assert upstream.send_message.await_count == 2
        delivered = [call.kwargs["text"] for call in context1.bot.send_message.await_args_list]
        assert delivered == [RESULT_TEXT, RESULT_TEXT]
        assert not hw.is_busy
