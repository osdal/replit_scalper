"""Тест переоткрытия строки trades при продолжении reverse-цепочки."""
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
        self.row = {"id": 1, "is_open": 0, "status": "closed", "pnl": -0.3882,
                    "commission": 0.0528, "exit_time": "2026-11-28T17:08:51",
                    "exit_reason": "REVERSE_BE", "cycle_close_reason": "chain_tp"}
        self.calls = []

    async def patch_trade(self, tid, payload):
        self.calls.append(payload)
        self.row.update(payload)
        return True


def _tracker(rep):
    t = object.__new__(PositionTracker)
    t.reporter = rep
    t.log = Log()
    t._trade_id = 1
    t._last_leg_pnl = 0.3926
    return t


def test_reopen_payload_preserves_cumulative_pnl():
    rep = Reporter()
    ok = asyncio.run(_tracker(rep).update_open_trade("LONG", 0.01704, 402.0))
    assert ok is True
    p = rep.calls[0]
    assert p["is_open"] is True and p["status"] == "open"
    assert p["exit_time"] is None and p["exit_reason"] is None
    assert p["cycle_close_reason"] is None
    assert "pnl" not in p and "commission" not in p
    assert rep.row["pnl"] == -0.3882 and rep.row["commission"] == 0.0528
    assert rep.row["is_open"] == 1 and rep.row["exit_time"] is None


def test_reopen_payload_includes_current_leg_sl_tp():
    import types
    rep = Reporter()
    t = _tracker(rep)
    t.position = types.SimpleNamespace(sl_price=0.0165, tp1_price=0.0176, tp2_price=0.0176)
    ok = asyncio.run(t.update_open_trade("LONG", 0.01704, 402.0))
    assert ok is True
    p = rep.calls[0]
    assert p["sl_price"] == 0.0165
    assert p["tp1_price"] == 0.0176
    assert p["tp2_price"] == 0.0176


def test_three_leg_chain_row_stays_open():
    rep = Reporter()
    t = _tracker(rep)
    for direction, price, qty in (("SHORT", 0.01717, 570.0),
                                  ("LONG", 0.01764, 1484.0),
                                  ("LONG", 0.01704, 402.0)):
        # симуляция close от apply_hit_async перед новой ногой
        rep.row.update(is_open=0, status="closed",
                       exit_time="2026-11-28T17:08:51", exit_reason="REVERSE_BE")
        asyncio.run(t.update_open_trade(direction, price, qty))
        assert rep.row["is_open"] == 1
        assert rep.row["exit_time"] is None
        assert rep.row["exit_reason"] is None
    assert len(rep.calls) == 3
    assert rep.row["direction"] == "LONG" and rep.row["qty"] == 402.0


def test_intermediate_tp1_of_three_leg_chain_does_not_finalize():
    import types
    import main
    # шаг1 и шаг2 продолжаются: report_result/убыток не считаем; шаг3 финальный
    leg1 = types.SimpleNamespace(remaining_qty=1484.0)
    leg2 = types.SimpleNamespace(remaining_qty=402.0)
    leg3 = types.SimpleNamespace(remaining_qty=0.0)
    assert main._tp1_chain_finalizes(leg1, True) is False
    assert main._tp1_chain_finalizes(leg2, True) is False
    assert main._tp1_chain_finalizes(leg3, False) is True
