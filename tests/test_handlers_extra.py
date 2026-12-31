"""/jrmem 与 /jrpre 路由的轻量异步边界测试（不连接真实 Telegram）。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.db import BEIJING_TZ
from bot.handlers import register_handlers
from bot.jr import PreverifyResult
from bot.targets import JR_FREE_DAILY_LIMIT


class _FakeApplication:
    """只记录 register_handlers 注册的回调，不创建真实 Bot。"""

    def __init__(self):
        self.handlers = []
        self.error_handler = None

    def add_handler(self, handler, group=0):
        self.handlers.append(handler)

    def add_error_handler(self, callback, group=0):
        self.error_handler = callback


class _NullAsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _fake_db(meta_map=None, *, reset_count=1, usage_map=None):
    return SimpleNamespace(
        all_account_meta=AsyncMock(return_value=dict(meta_map or {})),
        reset_jr_membership=AsyncMock(return_value=reset_count),
        all_jr_daily_usage=AsyncMock(return_value=dict(usage_map or {})),
    )


def _fake_app(db, *, pool_phones=()):
    return SimpleNamespace(
        db=db,
        pool=SimpleNamespace(accounts={phone: object() for phone in pool_phones}),
        accepting=True,
    )


def _handler_callbacks(app):
    application = _FakeApplication()
    register_handlers(application, app)
    callbacks = {}
    for handler in application.handlers:
        callback = getattr(handler, "callback", None)
        if callback is not None:
            callbacks[callback.__name__] = callback
    return callbacks


def _make_update(text: str, *, reply_result=None):
    msg = SimpleNamespace(text=text, reply_text=AsyncMock(return_value=reply_result))
    update = SimpleNamespace(effective_message=msg, effective_chat=SimpleNamespace(id=100))
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    return update, msg, context


async def test_jrmem_list_shows_unknown_free_member_and_detection_times():
    checked_free = datetime(2026, 6, 15, 8, 30, tzinfo=BEIJING_TZ).timestamp()
    checked_member = datetime(2026, 6, 14, 23, 5, tzinfo=BEIJING_TZ).timestamp()
    meta_map = {
        "13800001001": {"jr_membership": "unknown", "jr_membership_checked_at": 0},
        "13800002002": {"jr_membership": "free", "jr_membership_checked_at": checked_free},
        "13800003003": {"jr_membership": "member", "jr_membership_checked_at": checked_member},
    }
    db = _fake_db(meta_map)
    app = _fake_app(db, pool_phones=["13800004004"])
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update("/jrmem")

    await on_jrmem(update, context)

    db.all_account_meta.assert_awaited_once()
    db.reset_jr_membership.assert_not_awaited()
    db.all_jr_daily_usage.assert_not_awaited()
    msg.reply_text.assert_awaited_once()
    text = msg.reply_text.await_args.args[0]
    assert "• 13800001001：未检测（最近检测：从未）" in text
    assert "• 13800002002：免费号（最近检测：06-15 08:30）" in text
    assert "• 13800003003：已确认会员（最近检测：06-14 23:05）" in text
    # 仅存在于协议号池中的号码也会列出，缺省视为未检测。
    assert "• 13800004004：未检测（最近检测：从未）" in text
    assert "重置只清除会员标记，不清冷却、今日额度、预验记录。" in text
    assert "/jrmem reset all" in text


async def test_jrmem_reset_all_passes_none_and_explains_mark_only_semantics():
    db = _fake_db({"13800001001": {"jr_membership": "member"}}, reset_count=2)
    app = _fake_app(db, pool_phones=["13800002002"])
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update("/jrmem reset all")

    await on_jrmem(update, context)

    db.reset_jr_membership.assert_awaited_once_with(None)
    db.all_jr_daily_usage.assert_not_awaited()
    msg.reply_text.assert_awaited_once()
    text = msg.reply_text.await_args.args[0]
    assert "已将 2 个账号的巨人会员标记重置为「未检测」" in text
    assert "仅重置会员标记" in text
    assert "冷却、今日免费额度、预验记录保持不变" in text
    assert "免费号今日额度已满时，要等次日才会重新验证" in text


async def test_jrmem_reset_unique_tail_reports_exhausted_free_quota():
    phone = "13800138000"
    db = _fake_db(
        {phone: {"jr_membership": "member"}},
        reset_count=1,
        usage_map={phone: JR_FREE_DAILY_LIMIT},
    )
    app = _fake_app(db)
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update("/jrmem reset 8000")

    await on_jrmem(update, context)

    db.reset_jr_membership.assert_awaited_once_with([phone])
    db.all_jr_daily_usage.assert_awaited_once_with()
    msg.reply_text.assert_awaited_once()
    text = msg.reply_text.await_args.args[0]
    assert f"已将 {phone} 的巨人会员标记重置为「未检测」（更新 1 条记录）" in text
    assert "冷却、今日免费额度、预验记录保持不变。" in text
    assert (
        f"该账号今日免费额度已用 {JR_FREE_DAILY_LIMIT}/{JR_FREE_DAILY_LIMIT}，"
        "需等次日才会重新验证。"
    ) in text


async def test_jrmem_reset_unique_tail_under_quota_omits_exhausted_notice():
    phone = "13800138000"
    db = _fake_db(
        {phone: {"jr_membership": "free"}},
        reset_count=1,
        usage_map={phone: JR_FREE_DAILY_LIMIT - 1},
    )
    app = _fake_app(db)
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update("/jrmem reset 8000")

    await on_jrmem(update, context)

    db.reset_jr_membership.assert_awaited_once_with([phone])
    db.all_jr_daily_usage.assert_awaited_once_with()
    text = msg.reply_text.await_args.args[0]
    assert f"已将 {phone} 的巨人会员标记重置为「未检测」" in text
    assert "冷却、今日免费额度、预验记录保持不变。" in text
    assert "今日免费额度已用" not in text
    assert "需等次日才会重新验证" not in text


async def test_jrmem_reset_ambiguous_tail_requires_longer_selector_without_reset():
    phones = ["13800001234", "13900001234", "13800005678"]
    meta_map = {phone: {"jr_membership": "member"} for phone in phones}
    db = _fake_db(meta_map, reset_count=2)
    app = _fake_app(db)
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update("/jrmem reset 1234")

    await on_jrmem(update, context)

    db.reset_jr_membership.assert_not_awaited()
    db.all_jr_daily_usage.assert_not_awaited()
    msg.reply_text.assert_awaited_once_with(
        "匹配到多个协议号，请使用完整手机号或更长尾号：13800001234、13900001234"
    )


@pytest.mark.parametrize("selector", ["123", "abcd", "12a4"])
async def test_jrmem_reset_rejects_short_or_nonnumeric_selector_without_reset(selector):
    db = _fake_db({"13800001234": {"jr_membership": "member"}})
    app = _fake_app(db)
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update(f"/jrmem reset {selector}")

    await on_jrmem(update, context)

    db.reset_jr_membership.assert_not_awaited()
    db.all_jr_daily_usage.assert_not_awaited()
    msg.reply_text.assert_awaited_once_with(
        "用法：/jrmem reset all 或 /jrmem reset 手机号后四位以上"
    )


async def test_jrmem_reset_no_match_replies_cleanly_without_reset():
    db = _fake_db({"13800001234": {"jr_membership": "free"}})
    app = _fake_app(db)
    on_jrmem = _handler_callbacks(app)["on_jrmem"]
    update, msg, context = _make_update("/jrmem reset 9999")

    await on_jrmem(update, context)

    db.reset_jr_membership.assert_not_awaited()
    db.all_jr_daily_usage.assert_not_awaited()
    msg.reply_text.assert_awaited_once_with("未找到匹配的协议号。")


async def test_jrpre_shows_skipped_label_and_empty_results():
    db = _fake_db()
    app = _fake_app(db)
    app.track_request = lambda *args, **kwargs: _NullAsyncContext()
    app.jr = SimpleNamespace(
        preverify_lock=asyncio.Lock(),
        preverify_all=AsyncMock(
            return_value=[
                ("13800000001", PreverifyResult("skipped", "免费号今日额度已满，跳过预验")),
                ("13800000002", PreverifyResult("passed", "自动OCR通过")),
            ]
        ),
    )
    on_jrpre = _handler_callbacks(app)["on_jrpre"]

    progress = SimpleNamespace(text="", edit_text=AsyncMock())
    update, msg, context = _make_update("/jrpre", reply_result=progress)
    await on_jrpre(update, context)

    app.jr.preverify_all.assert_awaited_once()
    assert app.jr.preverify_all.await_args.kwargs["force"] is False
    progress.edit_text.assert_awaited_once()
    summary = progress.edit_text.await_args.args[0]
    assert "• 13800000001：⏭ 已跳过（免费号今日额度已满，跳过预验）" in summary
    assert "• 13800000002：✅ 自动OCR通过（自动OCR通过）" in summary
    assert "：skipped" not in summary
    context.bot.send_message.assert_not_awaited()

    empty_progress = SimpleNamespace(text="", edit_text=AsyncMock())
    empty_update, empty_msg, empty_context = _make_update("/jrpre", reply_result=empty_progress)
    app.jr.preverify_all = AsyncMock(return_value=[])
    await on_jrpre(empty_update, empty_context)
    empty_progress.edit_text.assert_awaited_once_with("暂无已登录协议号。")
    empty_context.bot.send_message.assert_not_awaited()


def test_parse_all_and_hw_shortcut_commands():
    from bot.handlers import parse_all_input, parse_hw_shortcut_lines

    assert parse_all_input("/all 13800138000", "mybot") == "13800138000"
    assert parse_all_input("/all+张三\n李四", "mybot") == "张三\n李四"
    assert parse_all_input("/all@otherbot 张三", "mybot") is None

    assert parse_hw_shortcut_lines("/bq1 xx冬 3xxxx4", "mybot") == ("/bq1", ["/bq1 xx冬 3xxxx4"])
    assert parse_hw_shortcut_lines("/bq1@mybot xx冬 3xxxx4\n李四 138####1234\n/lm1 王五", "mybot") == (
        "/bq1",
        ["/bq1 xx冬 3xxxx4", "/bq1 李四 138####1234", "/lm1 王五"],
    )
    assert parse_hw_shortcut_lines("/lm1", "mybot") == ("/lm1", [])
