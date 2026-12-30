import asyncio
import os
import time
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import TelegramError

from bot.app import BotApp
from bot.handlers import register_handlers
from scripts import healthcheck as health


@pytest.mark.parametrize("error", [None, TelegramError("mock")])
async def test_delete_failure_cancels_login(error):
    router = MagicMock()
    login = NS(is_active=True, cancel=AsyncMock(), submit=AsyncMock())
    register_handlers(router, NS(login=login))
    handler = router.add_handler.call_args_list[-1].args[0].callback
    message = NS(text="fake-sensitive", delete=AsyncMock(return_value=False, side_effect=error))
    bot = NS(send_message=AsyncMock())
    await handler(NS(message=message, effective_chat=NS(type="private", id=42)), NS(bot=bot))
    login.cancel.assert_awaited_once()
    login.submit.assert_not_awaited()
    assert "手动删除" in bot.send_message.await_args.kwargs["text"]
    assert message.text not in str(bot.send_message.await_args)


def app_stub():
    app = BotApp.__new__(BotApp)
    app.accepting = True
    app.pool = NS(stopping=False, close=AsyncMock())
    app._bg_tasks = set()
    app._failed_workers = 0
    return app


async def test_recovery_and_normal_cancellation():
    app = app_stub()
    started = asyncio.Event()
    calls = []
    async def worker():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError()
        started.set()
        await asyncio.Event().wait()
    task = app._spawn(app._supervise(worker, "demo", (0,)), name="demo")
    await asyncio.wait_for(started.wait(), 1)
    app.accepting = False
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(calls) == 2 and app._failed_workers == 0


async def test_exhaustion_and_heartbeat(tmp_path):
    app = app_stub()
    app.cfg = NS(database=tmp_path / "db")
    app.application = NS(updater=NS(running=True))
    path = tmp_path / "cxbot.heartbeat"
    assert not health.check_heartbeat(path)[0]
    app._write_heartbeat()
    assert health.check_heartbeat(path)[0]
    os.utime(path, (1, 1))
    assert not health.check_heartbeat(path)[0]
    worker = AsyncMock(side_effect=RuntimeError())
    task = app._spawn(app._supervise(worker, "demo", (0, 0, 0)), name="demo")
    await asyncio.gather(task, return_exceptions=True)
    assert worker.await_count == 4 and app._failed_workers == 1
    app._write_heartbeat()
    assert not health.check_heartbeat(path)[0]


async def test_shutdown_keeps_closing_after_stall():
    app = app_stub()
    app.cfg = NS(shutdown_timeout=0.05)
    app._initialized = False
    app.active_requests = {}
    app.login = NS(close=asyncio.Event().wait)
    app.ocr = NS(close=AsyncMock(side_effect=RuntimeError()))
    app.db = NS(close=AsyncMock())
    await asyncio.wait_for(app.close(), 1)
    app.pool.close.assert_awaited_once()
    app.db.close.assert_awaited_once()


def test_bursts_and_sustained_network_errors(tmp_path):
    now = time.time()
    path = tmp_path / "log"
    def line(age):
        ts = datetime.fromtimestamp(now-age, health.BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        return ts + ",123 [ERROR] telegram.ext.Updater: Exception happened while polling for updates. error_type=NetworkError\n"
    path.write_text("".join(map(line, [1, 2, 3, 4])))
    assert health.check_logs(path, 600, 3)[2] == 1
    (tmp_path / "log.1").write_text(line(61) + line(121))
    assert health.check_logs(path, 600, 3)[2] == 3
