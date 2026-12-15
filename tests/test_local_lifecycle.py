import asyncio
from unittest.mock import Mock, AsyncMock

import pytest

from bot.app import BotApp
from bot.db import Database


@pytest.mark.parametrize("operation", ["tx", "ping"])
async def test_cancel_before_begin_returns(tmp_path, monkeypatch, operation):
    db = await Database(tmp_path / "synthetic.db").open()
    started = asyncio.Event()
    execute = db.conn.execute

    async def pause_begin(sql, *args):
        cursor = await execute(sql, *args)
        started.set()
        await asyncio.Event().wait()
        return cursor

    def intercept(sql, *args):
        if sql == "BEGIN IMMEDIATE":
            return pause_begin(sql, *args)
        return execute(sql, *args)

    async def write():
        if operation == "ping":
            await db.ping(write=True)
        else:
            async with db.tx():
                pass

    try:
        with monkeypatch.context() as m:
            m.setattr(db.conn, "execute", intercept)
            task = asyncio.create_task(write())
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert not db.conn.in_transaction
        await db.ping(write=True)
    finally:
        await db.close()


async def test_release_during_cleanup():
    app = object.__new__(BotApp)
    app.active_requests = {}
    started, finish = asyncio.Event(), asyncio.Event()

    async def work():
        async with app.track_request("test"):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await finish.wait()

    task = asyncio.create_task(work())
    try:
        await started.wait()
        targets = await app.release_requests(wait_timeout=0.01)
        assert targets[0].task is task
        assert not task.done()
        from bot.handlers import _release_summary
        assert "尚未结束 1" in _release_summary(targets, 0)
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
    assert "已结束 1" in _release_summary(targets, 0)


@pytest.mark.parametrize("stage", ["logging", "close"])
async def test_run_releases_lock_on_error(monkeypatch, stage):
    app = object.__new__(BotApp)
    app.cfg = object()
    app.process_lock = Mock()
    app.db = Mock(open=AsyncMock(side_effect=RuntimeError("open")))
    app.close = AsyncMock(side_effect=RuntimeError("close"))
    handler = Mock()
    setup = Mock(return_value=handler)
    if stage == "logging":
        setup.side_effect = RuntimeError(stage)
    monkeypatch.setattr("bot.app.setup_logging", setup)
    with pytest.raises(RuntimeError, match=stage):
        await app.run()
    app.process_lock.close.assert_called_once()
    if stage == "close":
        handler.close.assert_called_once()
