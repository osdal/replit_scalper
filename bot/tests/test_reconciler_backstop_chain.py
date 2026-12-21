# -*- coding: utf-8 -*-
"""Reconciler после биржевого backstop на реверс-ноге продолжает цепочку.

Кейс OPUSDT #68576 (20.12.2026): backstop второй ноги (LONG 101.2) исполнился
в 20:56:21, а в 20:56:53 фоновый `_flat_position_reconciler` (опрос раз в 60с)
увидел флэт на бирже и просто финализировал сделку как REVERSE_BACKSTOP —
раньше свечного POSITION_SYNC с продолжением цепочки. В итоге третья нога
не открылась, хотя лимит глубины (2 из 4) и cum-loss cap это позволяли.

Теперь оба пути используют общий `_open_chain_leg_after_backstop`, а reconciler
перед stale-закрытием классифицирует причину и при REVERSE_BACKSTOP закрывает
ногу через `apply_hit_async(..., closed_by="backstop")` и открывает следующую.

Запуск: cd bot && python -m pytest tests/test_reconciler_backstop_chain.py -q
"""
import asyncio
import inspect
import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402

LOG = logging.getLogger("test-reconciler-backstop-chain")

TRADE_ID = 68576


def run(coro):
    return asyncio.run(coro)


def _cfg(**kw):
    base = dict(symbol="OPUSDT", mode="live", max_chain_legs=4)
    base.update(kw)
    return SimpleNamespace(**base)


def _pos(step=1, direction="LONG", **kw):
    base = dict(
        direction=direction,
        entry_price=0.06115,
        remaining_qty=101.2,
        reverse_chain_step=step,
        is_reverse=True,
        mode="live",
        preset="reverse",
        reversed_from_direction="SHORT",
        reversed_from_qty=148.0,
        reversed_from_entry=0.06075,
        sl_price=0.0600493,
        reject_reason=None,
        backstop_algo_id=3000002594025759,
        entry_fill_ms=1_797_040_000_000,
        entry_timestamp="2026-12-20T17:45:00",
        tp1_price=0.06220,
        tp2_price=0.06220,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class FakeClient:
    async def futures_symbol_ticker(self, symbol=None):
        return {"price": "0.06010"}


class FakeTracker:
    def __init__(self, pos=None):
        self.position = pos
        self._trade_id = TRADE_ID
        self._entry_fill_ms = 1_797_040_000_000
        self._last_chain_depth = 1
        self.opened = []
        self.updated = []
        self.applied = []
        self.saved = 0
        self.applied_pnl = -0.1761
        self.cycle_net = -0.1761

    def open(self, signal, qty, **kw):
        self.opened.append((signal, qty, kw))
        sl = 0.0615 if signal.direction == "SHORT" else 0.0595
        self.position = SimpleNamespace(
            direction=signal.direction,
            entry_price=signal.entry_price,
            sl_price=sl,
            total_qty=qty,
            remaining_qty=qty,
            reverse_chain_step=kw.get("reverse_chain_step", 0),
            is_reverse=True,
            mode="live",
            backstop_algo_id=None,
        )
        self._trade_id = None

    async def update_open_trade(self, direction, entry_price, qty):
        self.updated.append((direction, entry_price, qty))
        self._trade_id = TRADE_ID
        return True

    def _save_state(self):
        self.saved += 1

    async def apply_hit_async(self, hit, close_price, candle_time_ms, closed_by=None):
        self.applied.append((hit, close_price, closed_by))
        self.position = None
        self._trade_id = None
        return self.applied_pnl

    async def cycle_realized_net(self):
        return self.cycle_net, self.cycle_net, 0.0

    async def _exchange_cycle_summary(self, entry_ms, direction, **kwargs):
        return {
            "exit_price": 0.06010,
            "close_order_ids": [],
            "pnl": -0.1761,
            "commission": 0.01066,
        }


class FakeOrderMgr:
    def __init__(self, rev=(0.0605, 80.0, 0.0601)):
        self.cfg = _cfg()
        self.client = FakeClient()
        self.reverse_calls = []
        self.rev = rev
        self.backstops = []
        self.backstop_algo_id = None

    async def open_reverse_position(self, **kw):
        self.reverse_calls.append(kw)
        return self.rev

    async def cycle_loss_cap(self, **kw):
        return None

    async def _place_exchange_backstop(self, direction, sl, qty, exact_trigger=None):
        self.backstops.append((direction, sl, qty, exact_trigger))
        return 777

    async def _cancel_exchange_backstop(self, algo_id):
        return True


class Events:
    def __init__(self):
        self.msgs = []

    def info(self, msg):
        self.msgs.append(msg)


@pytest.fixture(autouse=True)
def _no_env_cap(monkeypatch):
    monkeypatch.delenv("MAX_CHAIN_LEGS", raising=False)
    monkeypatch.delenv("REVERSE_LOSSCAP_ENABLED", raising=False)
    monkeypatch.setattr(
        main, "_CUM_CAP", SimpleNamespace(enabled=False, pct=20.0, usd_cap=0.0)
    )


# --------------------------------------------------------------------------- #
# _open_chain_leg_after_backstop                                              #
# --------------------------------------------------------------------------- #

def test_opens_next_leg_after_backstop_live():
    cfg, om, tracker, ev = _cfg(), FakeOrderMgr(), FakeTracker(), Events()
    pos = _pos(step=1, direction="LONG")
    res = run(main._open_chain_leg_after_backstop(
        cfg, tracker, om, LOG, ev,
        pos=pos, trade_id=TRADE_ID, cycle_net=-0.1761,
        pos_mode="live", notifier=None,
    ))
    assert res is not None
    assert res["step"] == 2
    assert res["direction"] == "SHORT"
    assert res["entry"] == 0.0605 and res["qty"] == 80.0 and res["tp"] == 0.0601
    # Сайзинг: биржа в флэте (N=0), весь net цикла в net_realized, шаг 1.
    call = om.reverse_calls[0]
    assert call["original_direction"] == "LONG"
    assert call["original_qty"] == 101.2
    assert call["net_position"] == 0.0
    assert call["net_realized"] == pytest.approx(-0.1761)
    assert call["step"] == 1
    assert call["mode"] == "live"
    assert call["position_entry"] == pytest.approx(0.06115)
    # Трекер переведён на новую ногу, trade_id сохранён.
    assert tracker.opened and tracker.opened[0][0].direction == "SHORT"
    assert tracker.opened[0][1] == 80.0
    kw = tracker.opened[0][2]
    assert kw["reverse_chain_step"] == 2
    assert kw["is_reverse"] is True
    assert kw["reversed_from_pnl"] == pytest.approx(-0.1761)
    assert tracker.updated == [("SHORT", 0.0605, 80.0)]
    assert tracker._trade_id == TRADE_ID
    # Биржевой backstop новой ноги выставлен от её виртуального SL.
    assert len(om.backstops) == 1
    assert om.backstops[0][0] == "SHORT"
    assert om.backstops[0][2] == 80.0
    assert tracker.position.backstop_algo_id == 777
    assert any("REVERSE_CHAIN_OPEN" in m and "step=2" in m for m in ev.msgs)


def test_paper_mode_does_not_place_backstop():
    cfg = _cfg(mode="paper")
    om, tracker = FakeOrderMgr(), FakeTracker()
    pos = _pos(step=1, direction="LONG", mode="paper")
    res = run(main._open_chain_leg_after_backstop(
        cfg, tracker, om, LOG, Events(),
        pos=pos, trade_id=TRADE_ID, cycle_net=-0.1,
        pos_mode="paper", notifier=None,
    ))
    assert res is not None
    assert om.backstops == []
    assert om.reverse_calls[0]["mode"] == "paper"


def test_depth_limit_blocks_next_leg():
    cfg = _cfg(max_chain_legs=4)
    om, tracker = FakeOrderMgr(), FakeTracker()
    pos = _pos(step=3, direction="LONG")  # 4-я нога из 4 → лимит достигнут
    res = run(main._open_chain_leg_after_backstop(
        cfg, tracker, om, LOG, Events(),
        pos=pos, trade_id=TRADE_ID, cycle_net=-0.5,
        pos_mode="live", notifier=None,
    ))
    assert res is None
    assert om.reverse_calls == []
    assert tracker.opened == []


def test_cum_loss_cap_blocks_next_leg(monkeypatch):
    async def _hit(*a, **kw):
        return True

    monkeypatch.setattr(main, "_backstop_chain_cum_cap", _hit)
    om, tracker = FakeOrderMgr(), FakeTracker()
    res = run(main._open_chain_leg_after_backstop(
        _cfg(), tracker, om, LOG, Events(),
        pos=_pos(step=1), trade_id=TRADE_ID, cycle_net=-2.5,
        pos_mode="live", notifier=None,
    ))
    assert res is None
    assert om.reverse_calls == []
    assert tracker.opened == []


def test_sizing_failure_returns_none():
    om, tracker = FakeOrderMgr(rev=None), FakeTracker()
    res = run(main._open_chain_leg_after_backstop(
        _cfg(), tracker, om, LOG, Events(),
        pos=_pos(step=1), trade_id=TRADE_ID, cycle_net=-0.2,
        pos_mode="live", notifier=None,
    ))
    assert res is None
    assert om.reverse_calls and tracker.opened == []
    assert tracker.updated == []


def test_nothing_to_hedge_returns_none():
    om, tracker = FakeOrderMgr(rev=(0.0605, 0.0, 0.0612)), FakeTracker()
    res = run(main._open_chain_leg_after_backstop(
        _cfg(), tracker, om, LOG, Events(),
        pos=_pos(step=1), trade_id=TRADE_ID, cycle_net=-0.2,
        pos_mode="live", notifier=None,
    ))
    assert res is None
    assert tracker.opened == []


# --------------------------------------------------------------------------- #
# _reconciler_close_and_continue_after_backstop                              #
# --------------------------------------------------------------------------- #

def test_reconciler_closes_leg_and_continues_chain():
    om, ev = FakeOrderMgr(), Events()
    tracker = FakeTracker(pos=_pos(step=1, direction="LONG"))
    handled, opened = run(main._reconciler_close_and_continue_after_backstop(
        _cfg(), tracker, om, LOG, ev,
        pos=tracker.position, trade_id=TRADE_ID, notifier=None,
    ))
    assert handled is True
    assert opened is not None and opened["step"] == 2
    assert opened["direction"] == "SHORT"
    # Нога закрыта тем же путём, что в свечном POSITION_SYNC.
    assert tracker.applied == [("SL", 0.06010, "backstop")]
    # Следующая нога открыта на том же trade_id, сделка снова открыта.
    assert tracker.updated == [("SHORT", 0.0605, 80.0)]
    assert tracker._trade_id == TRADE_ID
    assert tracker.position is not None and tracker.position.direction == "SHORT"
    assert om.reverse_calls[0]["net_realized"] == pytest.approx(-0.1761)
    assert len(om.backstops) == 1


def test_reconciler_depth_limit_does_not_touch_tracker():
    cfg = _cfg(max_chain_legs=2)  # 2 ноги = 1 шаг; текущая нога step=1 → лимит
    om, ev = FakeOrderMgr(), Events()
    pos = _pos(step=1, direction="LONG")
    tracker = FakeTracker(pos=pos)
    handled, opened = run(main._reconciler_close_and_continue_after_backstop(
        cfg, tracker, om, LOG, ev,
        pos=pos, trade_id=TRADE_ID, notifier=None,
    ))
    assert (handled, opened) == (False, None)
    assert tracker.applied == []
    assert tracker.position is pos  # вызывающий закроет stale-путём
    assert om.reverse_calls == []
    assert any("REVERSE_CHAIN_STOP" in m for m in ev.msgs)


def test_reconciler_handles_open_error_after_closing_leg(monkeypatch):
    async def _boom(*a, **kw):
        raise RuntimeError("exchange down")

    monkeypatch.setattr(main, "_open_chain_leg_after_backstop", _boom)
    om, ev = FakeOrderMgr(), Events()
    tracker = FakeTracker(pos=_pos(step=1))
    handled, opened = run(main._reconciler_close_and_continue_after_backstop(
        _cfg(), tracker, om, LOG, ev,
        pos=tracker.position, trade_id=TRADE_ID, notifier=None,
    ))
    # Нога уже закрыта в трекере/БД — handled=True, чтобы не закрывать строку повторно.
    assert handled is True
    assert opened is None
    assert tracker.applied and tracker.position is None


# --------------------------------------------------------------------------- #
# Статические инварианты проводки                                             #
# --------------------------------------------------------------------------- #

def test_reconciler_wires_backstop_continuation():
    src = inspect.getsource(main._run_live_or_paper)
    reconciler_src = src[src.index("async def _flat_position_reconciler"):]
    reconciler_src = reconciler_src[:reconciler_src.index("async def _phantom_trade_reconciler")]
    assert "_classify_stale_close_reason(" in reconciler_src
    assert "_reconciler_close_and_continue_after_backstop(" in reconciler_src
    assert "if chain_continued:" in reconciler_src
    assert "continue" in reconciler_src
    # Свечной путь после backstop тоже идёт через общий helper.
    assert src.count("_open_chain_leg_after_backstop(") >= 1
    assert "_reconciler_close_and_continue_after_backstop(" in src
    assert "_open_chain_leg_after_backstop(" in inspect.getsource(
        main._reconciler_close_and_continue_after_backstop
    )
