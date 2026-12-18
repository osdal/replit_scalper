"""Тест: leg_pnl открытой ноги = плавающий PnL текущей ноги (со знаком)."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from position_tracker import PositionTracker  # noqa: E402


class Log:
    def warning(self, *a): pass
    def debug(self, *a): pass
    def info(self, *a): pass


class Reporter:
    def __init__(self):
        self.calls = []

    async def patch_trade(self, tid, payload):
        self.calls.append((tid, payload))
        return True


class OrderMgr:
    def __init__(self, upnl):
        self.upnl = upnl

    async def get_position_info(self):
        return {"unrealized_pnl": self.upnl}


def _tracker(rep, upnl, realized):
    t = object.__new__(PositionTracker)
    t.reporter = rep
    t.log = Log()
    t._trade_id = 7
    t.position = type("P", (), {"closed": False})()
    t.order_mgr = OrderMgr(upnl)

    async def _realized():
        return realized, 0.0, 0.0

    t.cycle_realized_net = _realized
    return t


def test_sync_unrealized_pnl_stores_negative_leg_pnl():
    rep = Reporter()
    t = _tracker(rep, upnl=-0.42, realized=0.15)
    asyncio.run(t.sync_unrealized_pnl())
    assert len(rep.calls) == 1
    tid, p = rep.calls[0]
    assert tid == 7
    assert p["leg_pnl"] == -0.42
    assert p["pnl"] == -0.27 and p["cycle_pnl"] == -0.27


def test_sync_unrealized_pnl_stores_positive_leg_pnl():
    rep = Reporter()
    t = _tracker(rep, upnl=0.33, realized=-0.10)
    asyncio.run(t.sync_unrealized_pnl())
    _, p = rep.calls[0]
    assert p["leg_pnl"] == 0.33
    assert p["pnl"] == 0.23


def test_reopen_resets_leg_pnl_to_zero():
    rep = Reporter()
    t = object.__new__(PositionTracker)
    t.reporter = rep
    t.log = Log()
    t._trade_id = 1
    t._last_leg_pnl = 0.3926
    t._last_chain_depth = 3
    assert asyncio.run(t.update_open_trade("LONG", 0.01704, 402.0)) is True
    p = rep.calls[0][1]
    assert p["leg_pnl"] == 0.0
    assert p["chain_depth"] == 3
