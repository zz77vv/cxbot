from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from bot.config import Config
from bot.db import Database
from bot.checkin import CheckinService, _hw_receipt
from bot.targets import HW
from bot.userbots import Account, AccountState, UserbotPool

NEW = "✨ [ 配给领取 ]\n连续服役: 1 天 ✨\n获得盒能: +50\n恢复生命: +1\n盒能: 393 生命: 100/100\n邀请好友 +100盒能+100AI点/人"
OLD = "[ 今日已配给 ]\n今日已领取（间隔24小时）\n距下次签到: 19小时26分钟"

@pytest.mark.parametrize("text,status",[(NEW,"success"),(OLD,"claimed")])
async def test_receipt(tmp_path,text,status):
    cfg=Config.load(tmp_path,dict(BOT_TOKEN="123456:"+"A"*32,ADMIN_ID="1",API_ID="1",API_HASH="a"*32))
    db=await Database(cfg.database).open()
    try:
        c=NS(is_connected=lambda:True,send_message=AsyncMock(return_value=NS(id=1)),
             get_messages=AsyncMock(return_value=[NS(id=2,out=False,text=text)]))
        pool=UserbotPool(cfg,db)
        account=Account("10001",tmp_path/"mock.session",c,AccountState.ONLINE)
        pool.accounts[account.phone]=account
        svc=CheckinService(pool,db)
        assert (await svc.run_one(account,HW)).status==status
        row=await db.get_checkin(account.phone,HW.key)
        assert row["last_status"]==status
        assert bool(row["last_success_at"])==(status=="success")
        delay=row["next_at"]-row["last_attempt_at"]
        if status=="claimed":
            assert 70020 <= delay < 70030
        else:
            assert 86400 <= delay < 87310
        assert (await svc.run_one(account,HW)).status=="skipped"
        c.send_message.assert_awaited_once()
    finally:
        await db.close()

def test_not_an_award():
    assert _hw_receipt("邀请好友 +100盒能+100AI点/人") is None
    assert _hw_receipt("配给领取失败 获得盒能: +50") is None
    assert _hw_receipt("今日已领取 距下次签到：5分钟").retry_after==360

def test_styled_countdown():
    for text in ("今日已配给\n**距下次签到:** **19小时26分钟**",
                 "今日已领取 距离下次签到：１９ 小时\u200b２６分钟"):
        assert _hw_receipt(text).retry_after == 70020
    assert _hw_receipt("今日已配给").retry_after == 1800


def test_manual_summary():
    from bot.handlers import checkin_summary
    from bot.checkin import CheckinResult as R
    import time
    rows = [(f"1000000{i:04d}", [
        ("巨人", R("skipped", category="banned" if i < 9 else "previous")),
        ("核武器", R("skipped", category="claimed" if i < 8 else "previous",
                     next_check=time.time()+1800))]) for i in range(10)]
    text = checkin_summary(rows)
    assert "已封禁：9" in text and "已领取：8" in text and "24小时内已签到：2" in text
    assert "本次成功" not in text and "1000000" not in text
    assert "下次检查" in text and "****0009" in text
    text = checkin_summary([("10001234",[("核武器",R("failed","测试"))]),
                            ("10002345",[("核武器",R("success"))])])
    assert "失败：1" in text and "本次成功：1" in text
