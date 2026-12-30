"""自动定时签到（24h 最小间隔 + 随机抖动）与手动防重入签到。"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import unicodedata
from dataclasses import dataclass, replace

from telethon.errors import FloodWaitError

from .db import Database
from .logging_setup import exception_summary, phone_tail
from .targets import CHECKIN_JITTER_MAX, CHECKIN_MIN_INTERVAL, HW, JR, TARGETS, TargetBot
from .userbots import (
    Account,
    AccountUnavailable,
    UserbotPool,
    find_button,
    msg_signature,
    wait_reply,
)

log = logging.getLogger(__name__)
MANUAL_TIMEOUT = 240.0
CHECKIN_RETRY_COOLDOWN = 1800


@dataclass(frozen=True)
class CheckinResult:
    status: str  # success | skipped | failed | timeout | unavailable | rate_limited
    reason: str = ""
    retry_after: int | None = None
    next_check: float | None = None
    category: str = ""


def _hw_receipt(text: str) -> CheckinResult | None:
    # Telethon 的 text 可能包含 Markdown；先去掉格式、不可见字符和空白。
    text = "".join(ch for ch in unicodedata.normalize("NFKC", text)
                   if not ch.isspace() and ch not in "*_`~" and unicodedata.category(ch) != "Cf")
    if any(word in text for word in ("失败", "未获得", "未领取")):
        return None
    if "今日已配给" in text or "今日已领取" in text:
        m = re.search(r"距(?:离)?下次签到:?(?:(\d{1,2})小时)?(?:(\d{1,2})分(?:钟)?)?(?!\d)", text)
        if m and any(m.groups()):
            hours, minutes = (int(x or 0) for x in m.groups())
            seconds = hours * 3600 + minutes * 60
            if minutes < 60 and seconds <= CHECKIN_MIN_INTERVAL:
                return CheckinResult("claimed", f"剩余{hours}小时{minutes}分钟", seconds + 60)
        return CheckinResult("claimed", "平台倒计时未知", CHECKIN_RETRY_COOLDOWN)
    if "配给领取" in text and re.search(r"获得盒能\s*[:：]\s*\+\s*[1-9]\d*", text):
        return CheckinResult("success", "配给领取成功")
    return None


class CheckinService:
    def __init__(self, pool: UserbotPool, db: Database, rng: random.Random | None = None):
        self.pool = pool
        self.db = db
        self.rng = rng or random.Random()
        self._tasks: dict[tuple[str, str], asyncio.Task] = {}
        self.manual_lock = asyncio.Lock()

    async def _perform(self, client, target: TargetBot) -> CheckinResult:
        rpc_timeout = self.pool.cfg.reply_timeout
        async with self.pool.rpc_slot():
            sent = await asyncio.wait_for(
                client.send_message(target.username, target.checkin_cmd), rpc_timeout
            )
        last_msg = None
        old_sig = None

        for label in target.checkin_buttons:
            msg = await wait_reply(
                client,
                target.username,
                sent.id,
                lambda m, kw=label: find_button(m, (kw,)) is not None,
                45.0,
                original=last_msg,
                old_sig=old_sig,
                rpc_timeout=rpc_timeout,
                rpc_slot=self.pool.rpc_slot,
            )
            if msg is None:
                return CheckinResult("failed", f"未找到按钮[{label}]")
            r, c, _ = find_button(msg, (label,))
            old_sig = msg_signature(msg)
            last_msg = msg
            async with self.pool.rpc_slot():
                await asyncio.wait_for(msg.click(r, c), rpc_timeout)

        def message_text(m):
            raw = getattr(m, "raw_text", None)
            if target.key == HW.key and isinstance(raw, str) and raw:
                return raw
            return getattr(m, "text", "") or ""

        def _confirmed(m) -> bool:
            text = message_text(m)
            if any(k in text for k in ("签到失败", "操作失败", "请求失败", "未获得")):
                return False
            if target.checkin_buttons and m.id == getattr(last_msg, "id", None) and msg_signature(m) == old_sig:
                return False
            if target.key == HW.key and _hw_receipt(text):
                return True
            return any(k in text for k in target.checkin_success_keywords)

        reply = await wait_reply(
            client,
            target.username,
            last_msg.id if last_msg else sent.id,
            _confirmed,
            target.checkin_timeout,
            original=last_msg,
            old_sig=old_sig,
            rpc_timeout=rpc_timeout,
            rpc_slot=self.pool.rpc_slot,
        )
        if reply is not None:
            if target.key == HW.key:
                receipt = _hw_receipt(message_text(reply))
                if receipt:
                    return receipt
            return CheckinResult("success", "已签到成功")
        return CheckinResult("timeout", "等待签到确认超时")

    async def run_one(self, account: Account, target: TargetBot) -> CheckinResult:
        try:
            async with self.pool.hold_account(account) as client:
                if target.key == JR.key:
                    get_meta = getattr(self.db, "get_account_meta", None)
                    if callable(get_meta):
                        meta = await get_meta(account.phone)
                        if meta and meta.get("jr_banned"):
                            return CheckinResult("skipped", "巨人已封禁", category="banned")
                # 24 小时检查放在账号锁内，杜绝定时调度与 /qd 并发撞车双签；失败/超时允许手动补签
                now = time.time()
                row = await self.db.init_checkin(
                    account.phone, target.key, now + self.rng.uniform(0, CHECKIN_MIN_INTERVAL)
                )
                if target.key == HW.key and row.get("last_status") == "claimed" and row["next_at"] > now:
                    return CheckinResult("skipped", "已领取", next_check=row["next_at"], category="claimed")
                last = row["last_success_at"]
                if last and now < last + CHECKIN_MIN_INTERVAL:
                    return CheckinResult("skipped", "24小时内已签到", next_check=row["next_at"], category="previous")

                try:
                    res = await self._perform(client, target)
                except FloodWaitError as exc:
                    await self.pool.mark_flood_wait(account, exc.seconds)
                    res = CheckinResult("rate_limited", f"限流({exc.seconds}s)")
                except TimeoutError:
                    res = CheckinResult("timeout", "通信超时")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning(
                        "签到异常 phone_tail=%s target=%s %s",
                        phone_tail(account.phone),
                        target.name,
                        exception_summary(exc),
                    )
                    res = CheckinResult("failed", type(exc).__name__)
        except AccountUnavailable:
            return CheckinResult("unavailable", "账号不可用")

        finished = time.time()
        delay_next = (
            CHECKIN_MIN_INTERVAL + self.rng.uniform(0, CHECKIN_JITTER_MAX)
            if res.status == "success"
            else CHECKIN_RETRY_COOLDOWN
        )
        if res.retry_after is not None:
            delay_next = res.retry_after
        next_at = max(finished + delay_next, account.flood_until)
        await self.db.record_checkin(
            account.phone,
            target.key,
            now=finished,
            next_at=next_at,
            status=res.status,
            success=(res.status == "success"),
        )
        return replace(res, next_check=next_at)

    async def run_manual_all(self) -> list[tuple[str, list[tuple[str, CheckinResult]]]]:
        accounts = tuple(self.pool.accounts.values())
        unfinished = CheckinResult("timeout", "总耗时超限")
        results = {acc.phone: [(t.name, unfinished) for t in TARGETS] for acc in accounts}

        async def _per_account(acc: Account):
            if len(accounts) > 1:
                await asyncio.sleep(self.rng.uniform(0, min(10.0, float(len(accounts)))))
            for idx, target in enumerate(TARGETS):
                results[acc.phone][idx] = (target.name, await self.run_one(acc, target))

        try:
            async with asyncio.timeout(MANUAL_TIMEOUT):
                await asyncio.gather(*(_per_account(acc) for acc in accounts))
        except TimeoutError:
            log.warning("手动批量签到超时")
        return list(results.items())

    async def _scheduler_loop(self, account: Account, target: TargetBot) -> None:
        while not self.pool.stopping:
            try:
                now = time.time()
                row = await self.db.init_checkin(
                    account.phone, target.key, now + self.rng.uniform(0, CHECKIN_MIN_INTERVAL)
                )
                delay = max(0.0, row["next_at"] - time.time())
                await asyncio.sleep(delay)
                res = await self.run_one(account, target)
                if res.status == "unavailable":
                    wait_s = max(60.0, min(600.0, account.flood_until - time.time()))
                    await asyncio.sleep(wait_s)
                elif res.status == "skipped":
                    latest = await self.db.get_checkin(account.phone, target.key)
                    last = latest["last_success_at"] if latest else 0.0
                    remain = (last + CHECKIN_MIN_INTERVAL) - time.time()
                    await asyncio.sleep(max(60.0, min(3600.0, remain)))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error(
                    "签到调度异常 phone_tail=%s target=%s %s",
                    phone_tail(account.phone),
                    target.name,
                    exception_summary(exc),
                )
                await asyncio.sleep(60)

    def ensure_scheduled(self, create_task, *, supervise=None) -> None:
        for acc in self.pool.accounts.values():
            for target in TARGETS:
                key = (acc.phone, target.key)
                if key not in self._tasks or self._tasks[key].done():
                    name = f"checkin:...{phone_tail(acc.phone)}:{target.name}"
                    def factory(account=acc, goal=target):
                        return self._scheduler_loop(account, goal)
                    coro = supervise(factory, name) if supervise else factory()
                    self._tasks[key] = create_task(coro, name=name)
