"""应用组装与生命周期管理（单实例锁、在途请求优雅排空、逆序停机）。"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
import signal
import sys
import time
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass

from telegram.ext import Application

from .balance import BalanceService
from .checkin import CheckinService
from .config import Config, ConfigError
from .db import Database
from .handlers import register_handlers, sync_admin_menu
from .hw import HWService
from .jr import JRService
from .logging_setup import exception_summary, setup_logging
from .login import LoginService
from .ocr import OCRService
from .targets import HW
from .userbots import UserbotPool
from .utils import ProcessLock

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ActiveRequest:
    task: asyncio.Task
    kind: str
    label: str
    started_at: float


class BotApp:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.process_lock = ProcessLock(cfg.database)
        self.db = Database(cfg.database)
        self.pool = UserbotPool(cfg, self.db)
        self.ocr = OCRService(timeout=cfg.ocr_timeout)
        self.balances = BalanceService(
            self.pool,
            cache_ttl=cfg.balance_cache_ttl,
            on_balance_updated=self._on_balance_updated,
        )
        self.hw = HWService(cfg, self.pool, self.balances, db=self.db)
        self.checkins = CheckinService(self.pool, self.db)
        self.jr = JRService(cfg, self.db, self.pool, self.balances, self.ocr)
        self.login = LoginService(cfg, self.pool, on_enrolled=self._on_account_enrolled)

        self.application = (
            Application.builder()
            .token(cfg.bot_token)
            .concurrent_updates(cfg.max_concurrency)
            .connect_timeout(cfg.reply_timeout)
            .read_timeout(cfg.reply_timeout)
            .write_timeout(cfg.export_timeout)
            .build()
        )

        self.accepting = True
        self.active_requests: dict[asyncio.Task, ActiveRequest] = {}
        self.stop_event = asyncio.Event()
        self._bg_tasks: set[asyncio.Task] = set()
        self._initialized = False
        self._failed_workers = 0

        register_handlers(self.application, self)

    @asynccontextmanager
    async def track_request(self, kind: str = "task", label: str = ""):
        task = asyncio.current_task()
        if task is not None:
            self.active_requests[task] = ActiveRequest(
                task=task,
                kind=kind,
                label=label or kind,
                started_at=time.monotonic(),
            )
        try:
            yield
        finally:
            if task is not None:
                self.active_requests.pop(task, None)

    def list_active_requests(self, *, exclude_current: bool = True) -> list[ActiveRequest]:
        current = asyncio.current_task() if exclude_current else None
        items = [
            req
            for task, req in self.active_requests.items()
            if task is not current and not task.done()
        ]
        items.sort(key=lambda r: r.started_at)
        return items

    async def release_requests(
        self,
        *,
        exclude_current: bool = True,
        wait_timeout: float = 5.0,
    ) -> list[ActiveRequest]:
        targets = self.list_active_requests(exclude_current=exclude_current)
        if not targets:
            return []
        tasks = [req.task for req in targets]
        for task in tasks:
            task.cancel()
        done, _ = await asyncio.wait(tasks, timeout=wait_timeout)
        for task in done:
            self.active_requests.pop(task, None)
        return targets

    def _on_balance_updated(self, phone: str, bot_key: str, value: int) -> None:
        if bot_key == HW.key and value > 0:
            self.hw.clear_insufficient(phone)

    async def _supervise(self, factory, name, delays=(5, 20, 60)):
        failures = 0
        while self.accepting and not self.pool.stopping:
            started = time.monotonic()
            try:
                await factory()
                if not self.accepting or self.pool.stopping:
                    return
                raise RuntimeError("unexpected exit")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if time.monotonic() - started >= 600:
                    failures = 0
                if failures >= len(delays):
                    raise
                log.warning("后台任务重试 task=%s delay=%s %s", name, delays[failures], exception_summary(exc))
                await asyncio.sleep(delays[failures])
                failures += 1

    def _write_heartbeat(self):
        path = self.cfg.database.parent / "cxbot.heartbeat"
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            tmp.write(str(self._failed_workers + int(not self.application.updater.running)))
        try:
            Path(tmp.name).replace(path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    async def _heartbeat_loop(self):
        while self.accepting:
            await asyncio.to_thread(self._write_heartbeat)
            await asyncio.sleep(30)

    def _spawn(self, coro, *, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            exc = None if t.cancelled() else t.exception()
            if self.accepting:
                self._failed_workers += 1
                log.error("后台任务停止 task=%s %s", name, exception_summary(exc) if exc else "stopped")
        task.add_done_callback(_done)
        return task

    def _on_account_enrolled(self) -> None:
        self.checkins.ensure_scheduled(self._spawn, supervise=self._supervise)

    async def _cache_purge_loop(self) -> None:
        while not self.pool.stopping:
            await asyncio.sleep(60)
            try:
                await self.db.purge_expired_cache(self.cfg.cache_dir)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("清理过期缓存失败", exc_info=exc)

    async def run(self) -> None:
        with ExitStack() as cleanup:
            self.process_lock.acquire()
            cleanup.callback(self.process_lock.close)
            log_handler = setup_logging(self.cfg)
            cleanup.callback(log_handler.close)
            cleanup.callback(logging.getLogger().removeHandler, log_handler)
            await self._run_services()

    async def _run_services(self) -> None:
        try:
            await self.db.open()
            await self.pool.start()
            await self.application.initialize()
            self._initialized = True
            await sync_admin_menu(self.application.bot, self.cfg.admin_id)
            await self.application.start()
            await self.application.updater.start_polling(drop_pending_updates=False)

            self.checkins.ensure_scheduled(self._spawn, supervise=self._supervise)
            bg_workers = [
                ("account-monitor", self.pool.monitor_loop),
                ("login-cleanup", self.login.cleanup_loop),
                ("cache-purge", self._cache_purge_loop),
                ("heartbeat", self._heartbeat_loop),
            ]
            if self.cfg.jr_auto_preverify:
                bg_workers.append(("jr-preverify", self.jr.preverify_loop))
            else:
                log.info("巨人每日自动预验证已关闭（按需触发验证）")
            for name, factory in bg_workers:
                self._spawn(self._supervise(factory, name), name=name)
            log.info("cxbot v3 启动完成，已加载协议号: %d", len(self.pool.accounts))

            loop = asyncio.get_running_loop()
            installed = []
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, self.stop_event.set)
                    installed.append(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            try:
                await self.stop_event.wait()
            finally:
                for sig in installed:
                    loop.remove_signal_handler(sig)
        finally:
            await self.close()

    async def close(self) -> None:
        self.accepting = False
        # 给 systemd 的 120 秒停止上限留出余量。各步骤共享总预算。
        limit = min(self.cfg.shutdown_timeout, 20.0)
        deadline = time.monotonic() + min(90.0, 4 * limit)

        async def run_step(name, action, slots):
            budget = max(0.0, min(limit, (deadline - time.monotonic()) / slots))
            task = asyncio.create_task(action())
            done, _ = await asyncio.wait({task}, timeout=budget)
            if not done:
                log.warning("关闭超时 step=%s", name)
                task.cancel()
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            elif not task.cancelled() and task.exception():
                log.warning("关闭异常 step=%s %s", name, exception_summary(task.exception()))

        if self._initialized and self.application.updater and self.application.updater.running:
            await run_step("polling", self.application.updater.stop, 5)

        pending = set(self.active_requests)
        if pending:
            _, pending = await asyncio.wait(pending, timeout=limit)
        self.pool.stopping = True
        pending.update(self._bg_tasks)
        for task in pending:
            task.cancel()
        if pending:
            _, stuck = await asyncio.wait(pending, timeout=min(5.0, limit / 2))
            if stuck:
                log.warning("取消等待超时 count=%d", len(stuck))

        steps = []
        if self._initialized:
            if self.application.running:
                steps.append(("application", self.application.stop))
            steps.append(("telegram", self.application.shutdown))
        steps.extend([("login", self.login.close), ("ocr", self.ocr.close),
                      ("pool", self.pool.close), ("database", self.db.close)])
        for i, (name, action) in enumerate(steps):
            await run_step(name, action, len(steps) - i)


def main() -> None:
    try:
        cfg = Config.load()
        asyncio.run(BotApp(cfg).run())
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"启动或运行失败：{type(exc).__name__}，请查看日志文件。", file=sys.stderr)
        raise SystemExit(1)
