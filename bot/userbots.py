"""Telethon 协议号池、原子 Session 保存与统一对话轮询。"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession, SQLiteSession

from .config import Config
from .db import Database
from .logging_setup import exception_summary, phone_tail

log = logging.getLogger(__name__)


def _transport_alive(client: Any) -> bool:
    """检查 Telethon 传输层是否真的在线。

    Telethon 的 ``is_connected()`` 只反映 ``_user_connected`` 标志：连接中途断开、
    后台自动重连反复失败时它仍可能返回 True，而 ``is_user_authorized()`` 又会返回
    首次成功后的缓存值，监控循环因此会把死连接一直当作在线。真实客户端额外检查
    sender 的传输状态；测试替身没有 ``_sender`` 时按原逻辑视为在线。
    """
    sender = getattr(client, "_sender", None)
    checker = getattr(sender, "_transport_connected", None)
    if not callable(checker):
        # 真实 Telethon 缺少私有探活接口时按不可信处理，避免退回“误判在线”；
        # 测试替身没有 _sender 时保持宽松。
        return sender is None and not isinstance(client, TelegramClient)
    try:
        return bool(checker())
    except Exception:
        return False


def _can_rebuild(client: Any) -> bool:
    """真实客户端或带 Telethon sender 的测试替身才允许重建。"""
    return isinstance(client, TelegramClient) or getattr(client, "_sender", None) is not None


class AccountState(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    UNAUTHORIZED = "unauthorized"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


class AccountUnavailable(RuntimeError):
    """协议号当前不可用（离线、忙碌、冷却中或正在停机）。"""


@dataclass
class Account:
    phone: str
    session_path: Path
    client: Any
    state: AccountState = AccountState.OFFLINE
    flood_until: float = 0.0
    error_type: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


def save_authorized_session(sessions_dir: Path, phone: str, session) -> Path:
    """仅保存已授权的 Session，使用独占原子链接防止覆盖已有账号。"""
    if not phone.isascii() or not phone.isdigit():
        raise ValueError("invalid_phone")
    sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = sessions_dir / ".pending"
    pending.mkdir(mode=0o700, exist_ok=True)
    if pending.is_symlink():
        raise ValueError("unsafe_session_dir")

    tmp = pending / f"{uuid.uuid4().hex}.session"
    final = sessions_dir / f"{phone}.session"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        saved = SQLiteSession(str(tmp))
        try:
            saved.set_dc(session.dc_id, session.server_address, session.port)
            saved.auth_key = session.auth_key
            saved.save()
        finally:
            saved.close()
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        os.link(tmp, final)
        return final
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            tmp.with_name(tmp.name + suffix).unlink(missing_ok=True)


def msg_signature(message: Any) -> tuple:
    return (
        getattr(message, "text", "") or "",
        tuple(
            tuple(getattr(b, "text", "") or "" for b in row)
            for row in (getattr(message, "buttons", None) or [])
        ),
        str(getattr(message, "edit_date", None)),
    )


def find_button(message: Any, keywords: tuple[str, ...]) -> tuple[int, int, str] | None:
    for r, row in enumerate(getattr(message, "buttons", None) or []):
        for c, btn in enumerate(row):
            label = getattr(btn, "text", "") or ""
            if any(k in label for k in keywords):
                return r, c, label
    return None


async def _read_with_retry(coro_factory, rpc_timeout: float, retries: int = 2, rpc_slot=None):
    """仅用于只读 get_messages 的短退避重试，绝不重试发送或点击。"""
    for attempt in range(retries + 1):
        try:
            if rpc_slot is None:
                return await asyncio.wait_for(coro_factory(), rpc_timeout)
            async with rpc_slot():
                return await asyncio.wait_for(coro_factory(), rpc_timeout)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                raise
            if attempt == retries:
                raise ConnectionError("telethon_rpc_cancelled") from None
            await asyncio.sleep(0.6 * (attempt + 1))
        except (ConnectionError, OSError):
            if attempt == retries:
                raise
            await asyncio.sleep(0.6 * (attempt + 1))


async def wait_reply(
    client: Any,
    bot_username: str,
    after_id: int,
    predicate: Callable[[Any], bool],
    timeout: float,
    *,
    original: Any = None,
    old_sig: tuple | None = None,
    interval: float = 0.8,
    rpc_timeout: float = 30.0,
    rpc_slot=None,
) -> Any | None:
    """只读轮询目标机器人回复（同时监听原消息编辑与新消息，渐进轮询 + 网络瞬断重试）。"""
    schedule = (0.25, 0.35, 0.5, 0.8)

    async def _poll():
        step = 0
        while True:
            if original is not None:
                refreshed = await _read_with_retry(
                    lambda: client.get_messages(bot_username, ids=original.id),
                    rpc_timeout,
                    rpc_slot=rpc_slot,
                )
                if (
                    refreshed
                    and not getattr(refreshed, "out", False)
                    and msg_signature(refreshed) != old_sig
                    and predicate(refreshed)
                ):
                    return refreshed
            msgs = await _read_with_retry(
                lambda: client.get_messages(bot_username, limit=10),
                rpc_timeout,
                rpc_slot=rpc_slot,
            )
            for m in sorted(msgs, key=lambda x: x.id):
                if m.id > after_id and not getattr(m, "out", False) and predicate(m):
                    return m
            sleep_s = min(interval, schedule[min(step, len(schedule) - 1)])
            step += 1
            await asyncio.sleep(sleep_s)

    try:
        return await asyncio.wait_for(_poll(), timeout)
    except TimeoutError:
        return None


class UserbotPool:
    """管理所有 Telethon 协议号。

    关键设计：将单账号会话锁 (account.lock) 与全局 RPC 并发信号量 (rpc_sem) 分离：
    - `use(account)` 持有账号锁和信号量，适合常规短时 RPC 交互；
    - `hold_account(account)` 仅持有账号锁，不占全局信号量（用于等待人工验证等长耗时操作），
      需要发起 RPC 时再短时进入 `rpc_slot()`。
    """

    def __init__(self, cfg: Config, db: Database, client_factory=None):
        self.cfg = cfg
        self.db = db
        self._factory = client_factory or self._default_factory
        self.accounts: dict[str, Account] = {}
        self.rpc_sem = asyncio.Semaphore(cfg.max_concurrency)
        self.stopping = False

    def _default_factory(self, session_or_path):
        is_mem = isinstance(session_or_path, MemorySession)
        return TelegramClient(
            session_or_path if is_mem else str(session_or_path),
            self.cfg.api_id,
            self.cfg.api_hash,
            flood_sleep_threshold=0,
            request_retries=1,
            connection_retries=1,
            auto_reconnect=False,
            receive_updates=False,
            raise_last_call_error=is_mem,
        )

    def load_sessions(self) -> tuple[Account, ...]:
        if self.accounts:
            return tuple(self.accounts.values())
        if not self.cfg.sessions_dir.is_dir():
            log.info("Session 目录不存在，等待管理员私聊 /login 添加协议号")
            return ()
        for path in sorted(self.cfg.sessions_dir.glob("*.session")):
            if not path.stem.isdigit() or path.is_symlink():
                log.warning("跳过非规范 Session 文件 phone_tail=%s", phone_tail(path.stem))
                continue
            try:
                self.accounts[path.stem] = Account(path.stem, path, self._factory(path))
            except Exception as exc:
                log.error(
                    "加载 Session 失败 phone_tail=%s %s",
                    phone_tail(path.stem),
                    exception_summary(exc),
                )
                self.accounts[path.stem] = Account(
                    path.stem, path, None, AccountState.ERROR, error_type=type(exc).__name__
                )
        return tuple(self.accounts.values())

    async def start(self) -> None:
        meta = await self.db.all_account_meta()
        self.load_sessions()
        for acc in self.accounts.values():
            acc.flood_until = meta.get(acc.phone, {}).get("flood_until", 0.0)
        await asyncio.gather(*(self.refresh(acc, reconnect=True) for acc in tuple(self.accounts.values())))

    def exists(self, phone: str) -> bool:
        return phone in self.accounts or (self.cfg.sessions_dir / f"{phone}.session").exists()

    def create_login_client(self):
        return self._factory(MemorySession())

    async def enroll(self, phone: str, session) -> Account:
        if self.stopping or self.exists(phone):
            raise AccountUnavailable("existing_or_stopping")
        path = save_authorized_session(self.cfg.sessions_dir, phone, session)
        acc = Account(phone, path, self._factory(path))
        self.accounts[phone] = acc
        await self.refresh(acc, reconnect=True)
        if acc.state != AccountState.ONLINE:
            raise AccountUnavailable("saved_but_reconnect_failed")
        return acc

    async def mark_flood_wait(self, account: Account, seconds: int) -> None:
        until = max(account.flood_until, time.time() + max(1, seconds))
        account.flood_until = until
        account.state = AccountState.UNAVAILABLE
        await self.db.set_flood_wait(account.phone, until)

    def any_flood_active(self) -> bool:
        now = time.time()
        return any(acc.flood_until > now for acc in self.accounts.values())

    async def _shutdown_client(
        self,
        account: Account,
        client: Any,
        timeout: float,
        label: str = "断开旧协议号客户端",
    ) -> None:
        """真正等旧客户端清理完；Telethon 的 disconnect() 返回 shield，超时前要拿住内部清理。"""
        if client is None:
            return
        try:
            if isinstance(client, TelegramClient):
                await asyncio.wait_for(client._disconnect_coro(), timeout)
            else:
                result = client.disconnect()
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, timeout)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                raise
            log.warning(
                "%s被取消 phone_tail=%s",
                label,
                phone_tail(account.phone),
            )
        except TimeoutError:
            log.warning(
                "%s超时 phone_tail=%s", label, phone_tail(account.phone)
            )
        except Exception as exc:
            log.warning(
                "%s失败 phone_tail=%s %s",
                label,
                phone_tail(account.phone),
                exception_summary(exc),
            )

    async def _rebuild_client(self, account: Account, timeout: float) -> None:
        """丢弃卡死的 Telethon 客户端，用磁盘上的 Session 新建一个。"""
        if self.stopping:
            raise ConnectionError("pool_stopping")
        old = account.client
        if old is not None:
            await self._shutdown_client(account, old, timeout)
            try:
                close = getattr(getattr(old, "session", None), "close", None)
                if callable(close):
                    close()
            except Exception as exc:
                log.warning(
                    "关闭旧协议号 Session 失败 phone_tail=%s %s",
                    phone_tail(account.phone),
                    exception_summary(exc),
                )
        account.client = None
        if self.stopping:
            raise ConnectionError("pool_stopping")
        account.client = self._factory(account.session_path)

    async def _ensure_connected(self, account: Account, timeout: float) -> None:
        """保证协议号有可用的真实传输连接；卡死或重连失败时重建客户端。"""
        if self.stopping:
            raise ConnectionError("pool_stopping")
        client = account.client
        if client is None:
            raise ConnectionError("telegram_client_missing")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, timeout)

        async def _wait(factory):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            return await asyncio.wait_for(factory(), remaining)

        async def _connect(client) -> None:
            try:
                await _wait(client.connect)
                # Telethon 1.42 的 connect() 不会清理旧 sender 上残留的
                # keepalive ping 状态。新连接刚建立时不可能有在途 ping，
                # 清掉遗留值，避免下一个 keepalive 周期立刻触发断线。
                sender = getattr(client, "_sender", None)
                if sender is not None and hasattr(sender, "_ping"):
                    sender._ping = None
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                raise ConnectionError("telethon_connect_cancelled") from None

        async def _rebuild() -> None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            log.warning(
                "协议号连接异常，重建客户端 phone_tail=%s",
                phone_tail(account.phone),
            )
            await self._rebuild_client(account, min(5.0, remaining))

        rebuilt = False
        if client.is_connected() and not _transport_alive(client):
            if not _can_rebuild(client):
                raise ConnectionError("telegram_transport_not_alive")
            await _rebuild()
            rebuilt = True
            client = account.client
        if not client.is_connected():
            sender = getattr(client, "_sender", None)
            stale_runtime = (
                getattr(client, "_updates_handle", None) is not None
                or getattr(sender, "_ping", None) is not None
            )
            if stale_runtime and _can_rebuild(client):
                # sender 掉线不会取消 client 的 update loop，也不会重置
                # _ping。复用这样的 client 会留下孤儿 update loop，并在
                # 15 分钟后撞 MessageBox；直接丢弃并用 Session 重建。
                await _rebuild()
                rebuilt = True
                client = account.client
                await _connect(client)
            else:
                try:
                    await _connect(client)
                except Exception:
                    if rebuilt or not _can_rebuild(client):
                        raise
                    await _rebuild()
                    rebuilt = True
                    client = account.client
                    await _connect(client)
        if not _transport_alive(account.client):
            if rebuilt or not _can_rebuild(account.client):
                raise ConnectionError("telegram_transport_not_alive")
            await _rebuild()
            client = account.client
            await _connect(client)
            if not _transport_alive(client):
                raise ConnectionError("telegram_transport_not_alive")

    async def refresh(self, account: Account, *, reconnect: bool = False) -> AccountState:
        async with account.lock:
            if account.flood_until > time.time():
                account.state = AccountState.UNAVAILABLE
                return account.state
            try:
                async with asyncio.timeout(self.cfg.reply_timeout):
                    if account.client is None:
                        account.state = AccountState.ERROR
                        if not reconnect:
                            return account.state
                        account.client = self._factory(account.session_path)
                    if not account.client.is_connected() or not _transport_alive(account.client):
                        account.state = AccountState.OFFLINE
                        if not reconnect:
                            return account.state
                        await self._ensure_connected(account, self.cfg.reply_timeout)
                    async with self.rpc_sem:
                        authorized = await account.client.is_user_authorized()
                account.state = AccountState.ONLINE if authorized else AccountState.UNAUTHORIZED
                account.error_type = ""
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                account.state = AccountState.ERROR
                account.error_type = "CancelledError"
                log.warning(
                    "协议号连接检查被取消 phone_tail=%s",
                    phone_tail(account.phone),
                )
            except FloodWaitError as exc:
                await self.mark_flood_wait(account, exc.seconds)
            except Exception as exc:
                account.state = AccountState.ERROR
                account.error_type = type(exc).__name__
                log.warning(
                    "协议号连接检查失败 phone_tail=%s %s",
                    phone_tail(account.phone),
                    exception_summary(exc),
                )
            return account.state

    @asynccontextmanager
    async def rpc_slot(self):
        async with self.rpc_sem:
            yield

    @asynccontextmanager
    async def hold_account(self, account: Account, *, wait: bool = True):
        """仅持有单账号会话锁（不占用全局 RPC 信号量），适合含人工等待的长流程。"""
        if not wait and account.lock.locked():
            raise AccountUnavailable("account_busy")
        async with account.lock:
            if self.stopping or account.flood_until > time.time() or account.state != AccountState.ONLINE:
                raise AccountUnavailable("account_unavailable")
            if not account.client:
                account.state = AccountState.OFFLINE
                raise AccountUnavailable("account_disconnected")
            if not account.client.is_connected() or not _transport_alive(account.client):
                try:
                    await self._ensure_connected(
                        account, min(10.0, self.cfg.reply_timeout)
                    )
                except Exception:
                    account.state = AccountState.OFFLINE
                    raise AccountUnavailable("account_disconnected") from None
                if not account.client.is_connected():
                    account.state = AccountState.OFFLINE
                    raise AccountUnavailable("account_disconnected")
            try:
                yield account.client
            except FloodWaitError as exc:
                await self.mark_flood_wait(account, exc.seconds)
                raise
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                account.state = AccountState.ERROR
                raise ConnectionError("telethon_rpc_cancelled") from None
            except (ConnectionError, OSError):
                account.state = AccountState.ERROR
                raise

    async def monitor_loop(self) -> None:
        while not self.stopping:
            try:
                await asyncio.sleep(self.cfg.reconnect_interval)
                accounts = tuple(self.accounts.values())
                results = await asyncio.gather(
                    *(self.refresh(acc, reconnect=True) for acc in accounts),
                    return_exceptions=True,
                )
                for acc, result in zip(accounts, results):
                    if isinstance(result, asyncio.CancelledError):
                        task = asyncio.current_task()
                        if task is not None and task.cancelling() > 0:
                            raise result
                        log.warning(
                            "协议号监控取消异常 phone_tail=%s",
                            phone_tail(acc.phone),
                        )
                        continue
                    if isinstance(result, Exception):
                        log.warning(
                            "协议号监控异常 phone_tail=%s %s",
                            phone_tail(acc.phone),
                            exception_summary(result),
                        )
                        continue
                    if isinstance(result, BaseException):
                        raise result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("协议号监控周期异常 %s", exception_summary(exc))

    async def close(self) -> None:
        self.stopping = True

        async def _disconnect(acc: Account):
            async with acc.lock:
                client = acc.client
                if client is None:
                    return
                await self._shutdown_client(
                    acc, client, self.cfg.reply_timeout, label="断开协议号"
                )
                try:
                    close = getattr(getattr(client, "session", None), "close", None)
                    if callable(close):
                        close()
                except Exception as exc:
                    log.warning(
                        "关闭协议号 Session 失败 phone_tail=%s %s",
                        phone_tail(acc.phone),
                        exception_summary(exc),
                    )
                acc.client = None
                acc.state = AccountState.OFFLINE

        await asyncio.gather(*(_disconnect(a) for a in tuple(self.accounts.values())))
