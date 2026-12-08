"""针对 13 项深度优化的专项单元与集成测试。"""
from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw
from telethon.tl.types import KeyboardButtonCallback

from bot.balance import BalanceResult, BalanceService
from bot.checkin import CheckinService
from bot.config import Config
from bot.db import Database
from bot.hw import HWService
from bot.jr import JRService, ManualVerifyManager
from bot.ocr import OCRError, recognize_duplicate_char_sync
from bot.targets import JR
from bot.userbots import Account, AccountState, UserbotPool, wait_reply
from bot.utils import KeyedLocks, ProcessLock, ProgressEditor


def _cfg(tmp_path: Path, **kw) -> Config:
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
        **kw,
    )


def _btn(text: str):
    return SimpleNamespace(text=text, button=KeyboardButtonCallback(text=text, data=text.encode()))


def _msg(mid: int, text: str = "", *, buttons=None, media=None, out=False, edit_date=None, sender_id=777, reply_to=None):
    return SimpleNamespace(
        id=mid,
        text=text,
        buttons=buttons,
        media=media,
        document=None,
        file=None,
        out=out,
        edit_date=edit_date,
        sender_id=sender_id,
        peer_id=SimpleNamespace(user_id=sender_id),
        reply_to_msg_id=reply_to,
        click=AsyncMock(return_value=SimpleNamespace(message="")),
    )


async def test_keyed_locks_cleans_up_entries():
    locks = KeyedLocks()
    async with locks.hold("k1"):
        assert locks.active_keys == 1
    assert locks.active_keys == 0


def test_process_lock_blocks_second_instance(tmp_path):
    db_path = tmp_path / "bot.db"
    l1 = ProcessLock(db_path)
    l2 = ProcessLock(db_path)
    l1.acquire()
    try:
        with pytest.raises(RuntimeError, match="禁止双开"):
            l2.acquire()
    finally:
        l1.close()
    # 释放后可重新获取
    l2.acquire()
    l2.close()


async def test_progress_editor_throttles_and_forces():
    fake_msg = SimpleNamespace(text="init", edit_text=AsyncMock())
    ed = ProgressEditor(fake_msg, min_interval=60.0)
    await ed.update("step 1")
    await ed.update("step 2")  # 被节流忽略
    assert fake_msg.edit_text.await_count == 1
    await ed.update("final", force=True)  # 强制刷新
    assert fake_msg.edit_text.await_count == 2


async def test_wait_reply_retries_transient_connection_error():
    good = _msg(2, "ok")
    client = SimpleNamespace(
        get_messages=AsyncMock(side_effect=[ConnectionError("net blip"), [good]])
    )
    res = await wait_reply(client, "@bot", 1, lambda m: m.text == "ok", timeout=5.0, interval=0.05)
    assert res is good
    assert client.get_messages.await_count == 2


async def test_manual_verify_retries_when_wrong_click_returns_new_captcha(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        cap1 = _msg(2, "安全验证，请点击下图", buttons=[[_btn("甲"), _btn("乙")]], media=object())
        cap2 = _msg(3, "安全验证，请点击下图（新图）", buttons=[[_btn("丙"), _btn("丁")]], media=object())
        cap2.click = AsyncMock(return_value=SimpleNamespace(message="验证通过"))
        final_res = _msg(5, "🔍共1条信息\n最终数据")

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=[_msg(1, "q", out=True), _msg(4, "q", out=True)]),
            # submit后收到cap1；cap1点错后刷新出cap2；cap2通过重提后收到final_res
            get_messages=AsyncMock(side_effect=[[cap1], cap1, [cap2], [final_res]]),
            download_media=AsyncMock(return_value=b"img-bytes"),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        balances = SimpleNamespace(
            query=AsyncMock(return_value=BalanceResult(ok=True, value=50)),
            invalidate=lambda *a, **kw: None,
        )
        ocr = SimpleNamespace(recognize_captcha=AsyncMock(side_effect=OCRError("LowConfidence")))
        manual = ManualVerifyManager(cfg)
        attempts_seen = []

        async def _ask(phone, img, labels, *, attempt=1, max_attempts=3, timeout=120.0):
            attempts_seen.append((attempt, labels))
            return 0  # 第一次点错甲，第二次点对丙

        manual.ask_admin = _ask
        jr = JRService(cfg, db, pool, balances, ocr, manual)
        res = await jr.query("verify_retry_case")
        assert res.ok and res.kind == "text" and "最终数据" in res.text
        assert attempts_seen == [(1, ["甲", "乙"]), (2, ["丙", "丁"])]
    finally:
        await db.close()


async def test_jr_incomplete_pagination_marked_partial_and_not_cached(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        # 标明共 3 页，但点下一页后返回同一页（页码未前进）
        page1 = _msg(2, "🔍共3条信息 (1/3)\n第一页", buttons=[[_btn("下一页")]])
        stuck_page = _msg(3, "🔍共3条信息 (1/3)\n第一页", buttons=[[_btn("下一页")]])

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "q", out=True)),
            get_messages=AsyncMock(side_effect=[[page1], page1, [stuck_page]]),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        # 预先设为近期已确认 free，顺便验证跳过导出按钮
        await db.set_jr_membership("10001", "free")
        balances = SimpleNamespace(
            query=AsyncMock(return_value=BalanceResult(ok=True, value=10)),
            invalidate=lambda *a, **kw: None,
        )
        jr = JRService(cfg, db, pool, balances, SimpleNamespace(), ManualVerifyManager(cfg))
        res = await jr.query("stuck_pages")
        assert res.ok and res.kind == "file" and res.partial is True
        assert "部分结果" in Path(res.file_path).read_text(encoding="utf-8")
        # 确认未写入完整缓存
        from bot.db import make_cache_key
        assert await db.get_cache(make_cache_key("jr", "stuck_pages")) is None
    finally:
        await db.close()


async def test_jr_skips_export_click_for_known_free_account(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        await db.set_jr_membership("10001", "free")
        single_page = _msg(2, "🔍共1条信息\n单页内容", buttons=[[_btn("导出数据")]])
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "q", out=True)),
            get_messages=AsyncMock(return_value=[single_page]),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        balances = SimpleNamespace(
            query=AsyncMock(return_value=BalanceResult(ok=True, value=10)),
            invalidate=lambda *a, **kw: None,
        )
        jr = JRService(cfg, db, pool, balances, SimpleNamespace(), ManualVerifyManager(cfg))
        res = await jr.query("known_free")
        assert res.ok and res.kind == "text" and "单页内容" in res.text
        # 关键断言：已知 free 号未点击导出按钮！
        assert single_page.click.await_count == 0
    finally:
        await db.close()


async def test_hw_remembers_insufficient_balance_and_clears_on_balance_update(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        c1 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(10, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(11, "❌ 盒能不足", reply_to=10)]),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account("10001", tmp_path / "1.session", c1, AccountState.ONLINE)

        hw = HWService(cfg, pool)
        r1 = await hw.query("item1")
        assert not r1.ok and r1.fatal_batch
        assert c1.send_message.await_count == 1

        # 第二次直接跳过，不再骚扰 @hewuqi
        r2 = await hw.query("item2")
        assert not r2.ok and r2.fatal_batch and "15 分钟" in r2.reason
        assert c1.send_message.await_count == 1

        # 解除冷却后可再次尝试
        hw.clear_insufficient("10001")
        await hw.query("item3")
        assert c1.send_message.await_count == 2
    finally:
        await db.close()


async def test_checkin_concurrent_calls_do_not_double_checkin(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        async def _slow_send(*a, **kw):
            await asyncio.sleep(0.05)
            return _msg(1, "/checkin", out=True)

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=_slow_send),
            get_messages=AsyncMock(return_value=[_msg(2, "签到成功")]),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        pool.accounts["10001"] = acc

        ck = CheckinService(pool, db)
        r1, r2 = await asyncio.gather(ck.run_one(acc, JR), ck.run_one(acc, JR))
        statuses = {r1.status, r2.status}
        assert statuses == {"success", "skipped"}
        assert client.send_message.await_count == 1
    finally:
        await db.close()


async def test_balance_double_checked_cache_prevents_stampede(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        async def _slow_send(*a, **kw):
            await asyncio.sleep(0.05)
            return _msg(1, "/balance", out=True)

        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=_slow_send),
            get_messages=AsyncMock(return_value=[_msg(2, "积分余额：66")]),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        pool.accounts["10001"] = acc

        bal = BalanceService(pool, cache_ttl=60)
        r1, r2 = await asyncio.gather(
            bal.query(acc, JR, use_cache=True),
            bal.query(acc, JR, use_cache=True),
        )
        assert r1.ok and r2.ok and r1.value == 66 and r2.value == 66
        assert client.send_message.await_count == 1
    finally:
        await db.close()


def test_ocr_adaptive_threshold_handles_lighter_glyphs():
    # 灰度 125（高于默认阈值 115，但低于自适应备选阈值 140）
    img = Image.new("RGB", (320, 120), "white")
    draw = ImageDraw.Draw(img)
    for i in range(4):
        x0 = 20 + i * 70
        draw.rectangle((x0, 55, x0 + 30, 100), fill=(125, 125, 125))
    buf = BytesIO()
    img.save(buf, format="PNG")

    readings = iter([
        ("字", 0.9), ("字", 0.9),
        ("文", 0.9), ("文", 0.9),
        ("字", 0.8), ("字", 0.85),
        ("天", 0.9), ("天", 0.9),
    ])

    class _Eng:
        def set_ranges(self, cs):
            pass

        def classification(self, b, probability=True, png_fix=True):
            t, c = next(readings)
            return {"text": t, "confidence": c}

    idx, ch, conf = recognize_duplicate_char_sync(buf.getvalue(), ["文", "字", "天", "地"], _Eng())
    assert idx == 1 and ch == "字" and conf == pytest.approx(0.8)


async def test_manual_verify_cancel_all(tmp_path):
    cfg = _cfg(tmp_path)
    mgr = ManualVerifyManager(cfg)
    loop = asyncio.get_running_loop()
    fut1 = loop.create_future()
    fut2 = loop.create_future()
    mgr._pending["t1"] = (fut1, 2)
    mgr._pending["t2"] = (fut2, 2)
    assert mgr.cancel_all() == 2
    assert fut1.cancelled() and fut2.cancelled()


async def test_track_and_release_requests(tmp_path):
    from bot.app import BotApp

    app = BotApp(_cfg(tmp_path))
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def worker():
        async with app.track_request("jr", "/jr 测试查询"):
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    t = asyncio.create_task(worker())
    await started.wait()

    # exclude_current=True 不会把自身（未在 track_request 中或当前任务）误计入
    async with app.track_request("status", "/status 状态检查"):
        active = app.list_active_requests(exclude_current=True)
        assert len(active) == 1
        assert active[0].kind == "jr"
        assert active[0].label == "/jr 测试查询"

        released = await app.release_requests(exclude_current=True)
        assert len(released) == 1
        assert released[0].label == "/jr 测试查询"

    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    with pytest.raises(asyncio.CancelledError):
        await t
    assert app.list_active_requests(exclude_current=False) == []
    await app.ocr.close()


async def test_hold_account_quick_reconnects_on_transient_disconnect(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        state = {"connected": False}

        async def _connect():
            state["connected"] = True

        client = SimpleNamespace(
            is_connected=lambda: state["connected"],
            connect=AsyncMock(side_effect=_connect),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        pool.accounts["10001"] = acc

        async with pool.hold_account(acc) as c:
            assert c is client
            assert state["connected"]
        client.connect.assert_awaited_once()
    finally:
        await db.close()


async def test_db_all_jr_daily_usage_batch(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        await db.inc_jr_daily_usage("10001", "2026-11-29")
        await db.inc_jr_daily_usage("10001", "2026-11-29")
        await db.inc_jr_daily_usage("10002", "2026-11-29")
        await db.inc_jr_daily_usage("10003", "2026-11-28")

        usage = await db.all_jr_daily_usage("2026-11-29")
        assert usage == {"10001": 2, "10002": 1}
    finally:
        await db.close()


async def test_hw_waits_for_briefly_busy_account_and_prefers_higher_cached_balance(tmp_path, monkeypatch):
    import bot.hw as hw_mod

    monkeypatch.setattr(hw_mod, "BUSY_POLL_INTERVAL", 0.05)
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        c1 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(10, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(11, "❌ 盒能不足", reply_to=10)]),
        )
        c2 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(20, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(21, "查询结果\n姓名：王五\n消耗 1 盒能", reply_to=20)]),
        )
        pool = UserbotPool(cfg, db)
        acc1 = Account("10001", tmp_path / "1.session", c1, AccountState.ONLINE)
        acc2 = Account("10002", tmp_path / "2.session", c2, AccountState.ONLINE)
        pool.accounts["10001"] = acc1
        pool.accounts["10002"] = acc2

        balances = BalanceService(pool, cache_ttl=60)
        balances.set_cached("10001", hw_mod.HW.key, 5)
        balances.set_cached("10002", hw_mod.HW.key, 20)

        # 模拟两个账号都在极短时间内被其他任务占用
        await acc1.lock.acquire()
        await acc2.lock.acquire()

        async def _release_soon():
            await asyncio.sleep(0.12)
            acc1.lock.release()
            acc2.lock.release()

        hw = HWService(cfg, pool, balances)
        releaser = asyncio.create_task(_release_soon())
        res = await hw.query("王五")
        await releaser
        assert res.ok and "王五" in res.text
        # 优先选了缓存盒能更高的 10002，10001 未被调用
        assert c2.send_message.await_count == 1
        assert c1.send_message.await_count == 0
    finally:
        await db.close()


async def test_hw_caches_zero_on_insufficient_balance(tmp_path):
    import bot.hw as hw_mod

    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        c1 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(10, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(11, "❌ 盒能不足", reply_to=10)]),
        )
        pool = UserbotPool(cfg, db)
        pool.accounts["10001"] = Account("10001", tmp_path / "1.session", c1, AccountState.ONLINE)
        balances = BalanceService(pool, cache_ttl=60)
        balances.set_cached("10001", hw_mod.HW.key, 10)

        hw = HWService(cfg, pool, balances)
        res = await hw.query("赵六")
        assert not res.ok
        assert balances.peek_cached("10001", hw_mod.HW.key) == 0
    finally:
        await db.close()


async def test_jr_preverify_sets_free_cooldown_and_force_free(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        c1 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(1, "probe", out=True)),
            get_messages=AsyncMock(return_value=[_msg(2, "未找到相关信息")]),
        )
        c2 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(3, "probe", out=True)),
            get_messages=AsyncMock(return_value=[_msg(4, "查询过于频繁，请 45 秒后再试")]),
        )
        pool = UserbotPool(cfg, db)
        acc1 = Account("10001", tmp_path / "1.session", c1, AccountState.ONLINE)
        acc2 = Account("10002", tmp_path / "2.session", c2, AccountState.ONLINE)
        pool.accounts["10001"] = acc1
        pool.accounts["10002"] = acc2

        jr = JRService(cfg, db, pool, SimpleNamespace(), SimpleNamespace(), ManualVerifyManager(cfg))
        r1 = await jr.preverify_account(acc1)
        r2 = await jr.preverify_account(acc2)
        assert r1.status == "already_ok"
        assert r2.status == "cooldown"

        m1 = await db.get_account_meta("10001")
        m2 = await db.get_account_meta("10002")
        assert m1["jr_cooldown_until"] > 0
        assert m2["jr_membership"] == "free"
        assert m2["jr_cooldown_until"] > 0
    finally:
        await db.close()


def test_ocr_second_tier_picks_highest_confidence_across_views():
    img = Image.new("RGB", (320, 120), "white")
    draw = ImageDraw.Draw(img)
    for i in range(4):
        x0 = 20 + i * 70
        draw.rectangle((x0, 55, x0 + 30, 100), fill="black")
    buf = BytesIO()
    img.save(buf, format="PNG")

    # 第 2 块在第一级双视图失败；进入第二级 3 个视图（0.45, 0.88, 0.50），不应在 0.45 时提前 break
    readings = iter([
        ("字", 0.9), ("字", 0.9),
        ("文", 0.9), ("文", 0.9),
        ("天", 0.2), ("地", 0.2),
        ("天", 0.9), ("天", 0.9),
        ("天", 0.45),  # denoised_crop (< 0.75)
        ("字", 0.88),  # -10° (>= 0.75) -> 应选中 '字' 而非 '天'
    ])

    class _Eng:
        def set_ranges(self, cs):
            pass

        def classification(self, b, probability=True, png_fix=True):
            t, c = next(readings)
            return {"text": t, "confidence": c}

    idx, ch, conf = recognize_duplicate_char_sync(buf.getvalue(), ["文", "字", "天", "地"], _Eng())
    assert idx == 1 and ch == "字" and conf == pytest.approx(0.88)


async def test_wait_reply_recovers_spurious_cancelled_error_and_respects_real_cancel():
    good = _msg(2, "ok")
    client = SimpleNamespace(
        get_messages=AsyncMock(side_effect=[asyncio.CancelledError(), [good]])
    )
    res = await wait_reply(client, "@bot", 1, lambda m: m.text == "ok", timeout=5.0, interval=0.05)
    assert res is good
    assert client.get_messages.await_count == 2

    # 真正的外部 task.cancel() 必须正常抛出 CancelledError
    slow_client = SimpleNamespace(get_messages=AsyncMock(return_value=[]))
    task = asyncio.create_task(wait_reply(slow_client, "@bot", 1, lambda m: False, timeout=10.0, interval=0.2))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_hold_account_converts_spurious_cancelled_error_to_connection_error(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        client = SimpleNamespace(is_connected=lambda: True)
        pool = UserbotPool(cfg, db)
        acc = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        pool.accounts["10001"] = acc

        with pytest.raises(ConnectionError, match="telethon_rpc_cancelled"):
            async with pool.hold_account(acc):
                raise asyncio.CancelledError()
        assert acc.state == AccountState.ERROR
    finally:
        await db.close()


async def test_wait_reply_releases_rpc_slot_between_polls(tmp_path):
    cfg = _cfg(tmp_path, max_concurrency=1)
    db = await Database(cfg.database).open()
    try:
        pool = UserbotPool(cfg, db)
        calls = 0

        async def _get_messages(*args, **kwargs):
            nonlocal calls
            calls += 1
            return [_msg(2, "ok")] if calls >= 2 else []

        client = SimpleNamespace(get_messages=AsyncMock(side_effect=_get_messages))
        task = asyncio.create_task(
            wait_reply(
                client, "@bot", 1, lambda m: m.text == "ok", timeout=5.0, interval=0.2, rpc_slot=pool.rpc_slot
            )
        )
        await asyncio.sleep(0.05)
        # 在轮询间隔期间，唯一的 rpc_sem 槽位必须可立即被其他协程获取
        async with asyncio.timeout(0.1):
            async with pool.rpc_slot():
                pass
        res = await task
        assert res is not None and res.text == "ok"
    finally:
        await db.close()


async def test_hw_waits_for_busy_account_after_idle_account_fails_insufficient(tmp_path, monkeypatch):
    import bot.hw as hw_mod

    monkeypatch.setattr(hw_mod, "BUSY_POLL_INTERVAL", 0.05)
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        c1 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(10, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(11, "❌ 盒能不足", reply_to=10)]),
        )
        c2 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(20, "q", out=True)),
            get_messages=AsyncMock(return_value=[_msg(21, "查询结果\n姓名：钱七\n消耗 1 盒能", reply_to=20)]),
        )
        pool = UserbotPool(cfg, db)
        acc1 = Account("10001", tmp_path / "1.session", c1, AccountState.ONLINE)
        acc2 = Account("10002", tmp_path / "2.session", c2, AccountState.ONLINE)
        pool.accounts["10001"] = acc1
        pool.accounts["10002"] = acc2

        # 账号 1 空闲（但会盒能不足），账号 2 暂时忙碌并在 0.12s 后释放
        await acc2.lock.acquire()

        async def _release_acc2():
            await asyncio.sleep(0.12)
            acc2.lock.release()

        hw = HWService(cfg, pool)
        releaser = asyncio.create_task(_release_acc2())
        res = await hw.query("钱七")
        await releaser
        assert res.ok and "钱七" in res.text
        assert c1.send_message.await_count == 1
        assert c2.send_message.await_count == 1
    finally:
        await db.close()


async def test_handlers_admin_only_blocks_even_if_reply_fails_and_ignores_edits(tmp_path):
    from telegram.error import TelegramError
    from telegram.ext import ApplicationHandlerStop
    from bot.app import BotApp
    from bot.handlers import parse_jr_input

    app = BotApp(_cfg(tmp_path))
    try:
        admin_only = app.application.handlers[-1][0].callback

        # 1. 非管理员私聊且 reply_text 抛出 TelegramError -> 仍必须阻断
        priv_msg = SimpleNamespace(reply_text=AsyncMock(side_effect=TelegramError("blocked")))
        u_non_admin = SimpleNamespace(
            edited_message=None,
            effective_user=SimpleNamespace(id=999),
            effective_chat=SimpleNamespace(type="private"),
            effective_message=priv_msg,
        )
        with pytest.raises(ApplicationHandlerStop):
            await admin_only(u_non_admin, None)
        priv_msg.reply_text.assert_awaited_once()

        # 2. 非管理员群聊 -> 静默阻断（不刷屏）
        grp_msg = SimpleNamespace(reply_text=AsyncMock())
        u_group = SimpleNamespace(
            edited_message=None,
            effective_user=SimpleNamespace(id=999),
            effective_chat=SimpleNamespace(type="group"),
            effective_message=grp_msg,
        )
        with pytest.raises(ApplicationHandlerStop):
            await admin_only(u_group, None)
        grp_msg.reply_text.assert_not_awaited()

        # 3. 管理员编辑历史消息 -> 阻断重放
        u_edit = SimpleNamespace(
            edited_message=SimpleNamespace(text="/jr test"),
            effective_user=SimpleNamespace(id=100),
            effective_chat=SimpleNamespace(type="private"),
            effective_message=SimpleNamespace(reply_text=AsyncMock()),
        )
        with pytest.raises(ApplicationHandlerStop):
            await admin_only(u_edit, None)

        assert parse_jr_input("/jr+12345") == "12345"
    finally:
        await app.ocr.close()


async def test_jr_auto_ocr_pass_skips_wait_reply_and_insufficient_switches_account(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        # 账号 1：自动 OCR 弹窗直接返回"验证通过"，重提后返回积分不足
        cap1 = _msg(2, "安全验证，请点击下图", buttons=[[_btn("甲"), _btn("乙")]], media=object())
        cap1.click = AsyncMock(return_value=SimpleNamespace(message="验证通过"))
        insuff = _msg(4, "积分不足，请先签到或充值")
        c1 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=[_msg(1, "q", out=True), _msg(3, "q", out=True)]),
            get_messages=AsyncMock(side_effect=[[cap1], [insuff]]),
            download_media=AsyncMock(return_value=b"fake-img"),
        )
        # 账号 2：积分充足，直接返回结果
        ok_msg = _msg(11, "🔍共1条信息\n换号成功数据")
        c2 = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(return_value=_msg(10, "q", out=True)),
            get_messages=AsyncMock(return_value=[ok_msg]),
        )

        pool = UserbotPool(cfg, db)
        acc1 = Account("10001", tmp_path / "1.session", c1, AccountState.ONLINE)
        acc2 = Account("10002", tmp_path / "2.session", c2, AccountState.ONLINE)
        pool.accounts["10001"] = acc1
        pool.accounts["10002"] = acc2

        balances = BalanceService(pool, cache_ttl=60)
        balances.set_cached("10001", JR.key, 50)
        balances.set_cached("10002", JR.key, 10)
        ocr = SimpleNamespace(recognize_captcha=AsyncMock(return_value=(0, "甲", 0.96)))

        jr = JRService(cfg, db, pool, balances, ocr, ManualVerifyManager(cfg))
        res = await jr.query("switch_on_insufficient")
        assert res.ok and "换号成功数据" in res.text
        # c1 的 get_messages 只被调用 2 次（收验证码 + 收重提后回复），说明验证通过后跳过了 wait_reply
        assert c1.get_messages.await_count == 2
        assert balances.peek_cached("10001", JR.key) == 0
    finally:
        await db.close()


async def test_checkin_failure_allows_manual_retry_without_24h_lock(tmp_path):
    cfg = _cfg(tmp_path)
    db = await Database(cfg.database).open()
    try:
        # 第一次发送后无回复触发超时；第二次返回签到成功
        client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(side_effect=[_msg(1, "/checkin", out=True), _msg(2, "/checkin", out=True)]),
            get_messages=AsyncMock(side_effect=[[], [_msg(3, "签到成功")]]),
        )
        pool = UserbotPool(cfg, db)
        acc = Account("10001", tmp_path / "1.session", client, AccountState.ONLINE)
        pool.accounts["10001"] = acc

        fast_target = SimpleNamespace(
            name=JR.name,
            key=JR.key,
            username=JR.username,
            checkin_cmd=JR.checkin_cmd,
            checkin_buttons=(),
            checkin_success_keywords=("签到成功",),
            checkin_timeout=0.05,
        )
        ck = CheckinService(pool, db)
        r1 = await ck.run_one(acc, fast_target)
        assert r1.status == "timeout"

        # 失败后允许立即再次补签，不被 24h 锁死
        r2 = await ck.run_one(acc, fast_target)
        assert r2.status == "success"

        # 真正成功后 24h 内跳过
        r3 = await ck.run_one(acc, fast_target)
        assert r3.status == "skipped"
    finally:
        await db.close()


async def test_app_close_cancels_pending_manual_verify_immediately(tmp_path):
    from bot.app import BotApp

    app = BotApp(_cfg(tmp_path))
    fut = asyncio.get_running_loop().create_future()
    app.manual_verify._pending["tok"] = (fut, 2)
    await app.close()
    assert fut.cancelled()
