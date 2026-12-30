import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import jr
from bot.query_log import QueryTrace


@pytest.mark.parametrize("label,price", [
    ("购买 5 积分", 5), ("💳 购买（10积分）", 10), ("购买:50积分", 50),
    ("购买(5积分", None), ("购买⑤积分", None), ("购买100积分", None), ("购买5.5积分", None), ("购买", None),
    ("购买 5 元", None), ("购买10积分 续费50积分", None),
])
def test_prices(label, price):
    button = SimpleNamespace(text=label)
    assert jr.approved_price(SimpleNamespace(buttons=[[button]])) == price
    assert jr.approved_price(SimpleNamespace(buttons=[[button, button]])) is None


def test_cancel_pages(monkeypatch):
    monkeypatch.setattr(jr, "parse_page_info", lambda msg: (1, 5))
    monkeypatch.setattr(jr, "clean_page_text", lambda msg: "first page")
    service = object.__new__(jr.JRService)
    with pytest.raises(jr.PagesCancelled) as err:
        asyncio.run(service._collect_pages(None, object(), AsyncMock(side_effect=asyncio.CancelledError)))
    assert err.value.partial == "first page"


def test_measure_errors():
    trace = QueryTrace(kind="jr")
    with pytest.raises(TimeoutError):
        with trace.measure("wait"):
            raise TimeoutError
    assert trace.timings["wait"] >= 0


def test_reconnect_filter(monkeypatch):
    import logging
    from bot import logging_setup

    ticks = iter([0, 2, 31])
    monkeypatch.setattr(logging_setup, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    record = logging.makeLogRecord(dict(name="telethon.network.mtprotosender",
                                        msg="Automatic reconnection failed 0 time(s)"))
    guard = logging_setup.ReconnectFilter()
    assert guard.filter(record)
    assert not guard.filter(record)
    assert guard.filter(record)
    assert "suppressed=1" in record.getMessage()
