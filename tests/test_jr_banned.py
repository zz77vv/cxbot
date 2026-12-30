import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.balance import BalanceResult
from bot.checkin import CheckinService
from bot.config import Config
from bot.db import Database
from bot.jr import JRService, classify_message
from bot.targets import HW, JR
from bot.userbots import Account, AccountState, UserbotPool


def _make_cfg(tmp_path: Path) -> Config:
    return Config(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        admin_id=100,
        api_id=1,
        api_hash="0123456789abcdef0123456789abcdef",
        database=tmp_path / "bot.db",
        sessions_dir=tmp_path / "sessions",
        log_file=tmp_path / "bot.log",
        cache_dir=tmp_path / "cache",
        max_concurrency=1,
        reply_timeout=5.0,
        export_timeout=5.0,
        jr_captcha_delay_min=0.0,
        jr_captcha_delay_max=0.0,
    )


def _msg(mid, text="", *, out=False):
    return SimpleNamespace(
        id=mid,
        text=text,
        raw_text=text,
        buttons=None,
        media=None,
        document=None,
        file=None,
        entities=None,
        out=out,
        edit_date=None,
        click=AsyncMock(return_value=SimpleNamespace(message="")),
    )


def test_classify_banned_message():
    assert classify_message(_msg(1, "🚫账户已封禁。如有疑问，请联系管理员。")) == "banned"
    assert classify_message(_msg(2, "账号已被封禁")) == "banned"
    assert classify_message(_msg(3, "查询失败")) == "failed"


async def test_db_jr_banned_migration_and_reset(tmp_path):
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE accounts (
            phone TEXT PRIMARY KEY,
            flood_until REAL NOT NULL DEFAULT 0,
            jr_cooldown_until REAL NOT NULL DEFAULT 0,
            jr_membership TEXT NOT NULL DEFAULT 'unknown',
            jr_membership_checked_at REAL NOT NULL DEFAULT 0,
            jr_preverify_date TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("INSERT INTO accounts(phone) VALUES('10000000001')")
    conn.commit()
    conn.close()

    db = await Database(db_file).open()
    try:
        meta = await db.get_account_meta("10000000001")
        assert meta["jr_banned"] == 0
        assert meta["jr_banned_at"] == 0.0

        await db.set_jr_banned("10000000001", True)
        await db.set_jr_banned("10000000002", True)
        meta1 = await db.get_account_meta("10000000001")
        assert meta1["jr_banned"] == 1
        assert meta1["jr_banned_at"] > 0

        first_ts = meta1["jr_banned_at"]
        await db.set_jr_banned("10000000001", True)
        assert (await db.get_account_meta("10000000001"))["jr_banned_at"] == first_ts

        assert await db.reset_jr_banned(["10000000001"]) == 1
        assert (await db.get_account_meta("10000000001"))["jr_banned"] == 0
        assert (await db.get_account_meta("10000000002"))["jr_banned"] == 1

        assert await db.reset_jr_banned(None) >= 1
        assert (await db.get_account_meta("10000000002"))["jr_banned"] == 0
    finally:
        await db.close()


async def test_jr_query_marks_banned_switches_account_and_skips_later(tmp_path):
    cfg = _make_cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        def make_client(reply_text):
            sent_box = {"id": 10}

            async def send_message(_target, _text):
                sent_box["id"] += 1
                return SimpleNamespace(id=sent_box["id"])

            async def get_messages(_target, limit=10):
                return [_msg(sent_box["id"] + 1, reply_text)]

            return SimpleNamespace(
                is_connected=lambda: True,
                send_message=AsyncMock(side_effect=send_message),
                get_messages=AsyncMock(side_effect=get_messages),
                download_media=AsyncMock(),
            )

        c_banned = make_client("🚫账户已封禁。如有疑问，请联系管理员。")
        c_ok = make_client("未找到相关信息")

        pool = UserbotPool(cfg, db)
        acc1 = Account("10000000001", tmp_path / "a1.session", c_banned, AccountState.ONLINE)
        acc2 = Account("10000000002", tmp_path / "a2.session", c_ok, AccountState.ONLINE)
        pool.accounts = {acc1.phone: acc1, acc2.phone: acc2}

        queried = []

        async def fake_balance(acc, _target, use_cache=False):
            queried.append(acc.phone)
            return BalanceResult(ok=True, value=500 if acc.phone == acc1.phone else 100)

        balances = SimpleNamespace(
            query=AsyncMock(side_effect=fake_balance),
            invalidate=lambda *_a, **_k: None,
            set_cached=lambda *_a, **_k: None,
        )
        ocr = SimpleNamespace(recognize_captcha=AsyncMock())
        service = JRService(cfg, db, pool, balances, ocr)

        res1 = await service.query("test-banned-switch-1")
        assert res1.ok and res1.kind == "empty"
        assert (await db.get_account_meta(acc1.phone))["jr_banned"] == 1
        assert (await db.get_account_meta(acc2.phone))["jr_banned"] == 0

        # 后续选号应直接跳过已封禁账号；仅剩 1 个候选号时也无需再发 /balance
        queried.clear()
        await db.conn.execute("UPDATE accounts SET jr_cooldown_until=0 WHERE phone=?", (acc2.phone,))
        res2 = await service.query("test-banned-switch-2")
        assert res2.ok and res2.kind == "empty"
        assert acc1.phone not in queried
        assert queried == []
        assert c_ok.send_message.await_count == 2
    finally:
        await db.close()


async def test_preverify_detects_ban_and_clears_on_recovery(tmp_path):
    cfg = _make_cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        state = {"reply": "🚫账户已封禁。如有疑问，请联系管理员。"}
        sent_box = {"id": 100}

        async def send_message(_target, _text):
            sent_box["id"] += 1
            return SimpleNamespace(id=sent_box["id"])

        async def get_messages(_target, limit=10):
            return [_msg(sent_box["id"] + 1, state["reply"])]

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=send_message),
            get_messages=AsyncMock(side_effect=get_messages),
            download_media=AsyncMock(),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10000000003", tmp_path / "a3.session", client, AccountState.ONLINE)
        pool.accounts = {acc.phone: acc}
        balances = SimpleNamespace(
            query=AsyncMock(),
            invalidate=lambda *_a, **_k: None,
            set_cached=lambda *_a, **_k: None,
        )
        service = JRService(cfg, db, pool, balances, SimpleNamespace(recognize_captcha=AsyncMock()))

        r1 = await service.preverify_account(acc, force=True)
        assert r1.status == "banned"
        assert (await db.get_account_meta(acc.phone))["jr_banned"] == 1

        # 不带 force 时直接跳过并返回 banned
        r2 = await service.preverify_account(acc, force=False)
        assert r2.status == "banned"

        # 模拟解封后 force=True 探测正常 -> 自动清除封禁标记
        await db.conn.execute("UPDATE accounts SET jr_cooldown_until=0 WHERE phone=?", (acc.phone,))
        state["reply"] = "未找到相关信息"
        r3 = await service.preverify_account(acc, force=True)
        assert r3.status == "already_ok"
        assert (await db.get_account_meta(acc.phone))["jr_banned"] == 0
    finally:
        await db.close()


async def test_checkin_skips_jr_banned_but_keeps_hw(tmp_path):
    cfg = _make_cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        await db.set_jr_banned("10000000004", True)
        sent_targets = []

        async def send_message(target, _text):
            sent_targets.append(target)
            return SimpleNamespace(id=1)

        async def get_messages(_target, limit=10):
            return [_msg(2, "签到成功")]

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=send_message),
            get_messages=AsyncMock(side_effect=get_messages),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10000000004", tmp_path / "a4.session", client, AccountState.ONLINE)
        pool.accounts = {acc.phone: acc}

        svc = CheckinService(pool, db)
        res_jr = await svc.run_one(acc, JR)
        assert res_jr.status == "skipped"
        assert "封禁" in res_jr.reason
        assert JR.username not in sent_targets

        res_hw = await svc.run_one(acc, HW)
        assert res_hw.status == "success"
        assert HW.username in sent_targets
    finally:
        await db.close()
