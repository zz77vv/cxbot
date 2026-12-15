"""HW 抽取误杀/空成功与账号暂忙误判的回归测试。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import hw as hw_module
from bot.config import Config
from bot.db import Database, make_cache_key
from bot.hw import HWService, extract_hw_text
from bot.userbots import Account, AccountState, UserbotPool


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
        hw_cache_ttl=120,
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
async def _service(tmp_path, *, phones=("10001",), reply_text="查询结果\n姓名：张三\n消耗 2 盒能"):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        sent = _msg(10, "q", out=True)
        reply = _msg(11, reply_text, reply_to=10)
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=sent),
            get_messages=AsyncMock(return_value=[reply]),
        )
        pool = UserbotPool(cfg, db)
        for phone in phones:
            pool.accounts[phone] = Account(phone, tmp_path / f"{phone}.session", client, AccountState.ONLINE)
        yield cfg, db, HWService(cfg, pool, db=db), client
    finally:
        await db.close()


def test_extract_keeps_result_with_help_like_words_in_body():
    text = "查询结果\n姓名：示例用户\n备注：详见使用说明；支持多行批量复制\n消耗 2 盒能"
    assert extract_hw_text(SimpleNamespace(text=text, media=None)) == text


def test_extract_still_rejects_help_text_in_result_header_zone():
    msg = SimpleNamespace(text="查询结果\n使用帮助：请发送 /cx 姓名\n每次查询消耗 10 盒能", media=None)
    assert extract_hw_text(msg) == ""


async def test_unrecognized_reply_is_error_not_empty_success_or_cached(tmp_path, monkeypatch):
    async with _service(tmp_path) as (_, db, hw, _client):
        async def fake_wait_reply(*args, **kwargs):
            return _msg(11, "这是一条无法识别的普通回复", reply_to=10)

        monkeypatch.setattr(hw_module, "wait_reply", fake_wait_reply)
        query = "核武器测试查询 张三"
        result = await hw.query(query)

        assert not result.ok and result.kind == "error"
        assert "无法识别" in result.reason
        assert await db.get_cache(make_cache_key("hw", query)) is None


async def test_busy_account_not_counted_as_insufficient_and_retried(tmp_path, monkeypatch):
    async with _service(tmp_path, phones=("10001", "10002")) as (_, _, hw, _):
        calls: list[str] = []
        loop = asyncio.get_running_loop()

        async def fake_query_with_account(self, account, text, on_progress=None, trace=None):
            calls.append(account.phone)
            if account.phone == "10001":
                # 模拟 hold_account(wait=False) 与其它任务抢锁失败后的暂忙状态；
                # 短暂占用锁，使下一轮 idle 筛选等待而不是忙等。
                await account.lock.acquire()
                loop.call_later(0.012, account.lock.release)
                return None, "busy"
            return None, "insufficient"

        monkeypatch.setattr(HWService, "_query_with_account", fake_query_with_account)
        monkeypatch.setattr(hw_module, "BUSY_WAIT_TIMEOUT", 0.07)
        monkeypatch.setattr(hw_module, "BUSY_POLL_INTERVAL", 0.004)

        result = await hw.query("核武器暂忙测试")

        assert not result.ok and result.fatal_batch
        assert calls.count("10002") == 1
        assert calls.count("10001") >= 2
        assert "盒能不足" in result.reason and "持续忙碌" in result.reason
        assert "10001" not in hw._insufficient_until
