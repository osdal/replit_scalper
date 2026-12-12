"""Классификация stale-close: исполненный биржевой backstop = exit_reason "SL".

Кейс WLFIUSDT 12.12.2026: SHORT 1730 @ 0.00650 закрыт стопом
(`clientOrderId=botsl_WLFIUSDT_short`, MARK_PRICE trigger 0.006574 при
контрактной цене 0.00654), а в БД ушло `stale_close`, потому что филл не
совпал ни с TP1/TP2, ни с ценой биржевого TP. Теперь такой выход помечается
`SL`, но только при фактическом исполнении стопа.

Запуск: cd bot && python -m pytest tests/test_stale_close_backstop.py -q
"""
import asyncio
import logging
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402

LOG = logging.getLogger("test-stale-close-backstop")
CFG = SimpleNamespace(symbol="WLFIUSDT", mode="live")

ENTRY_MS = 1_797_040_000_000
BACKSTOP_ALGO_ID = 3000002544266720
BACKSTOP_ORDER_ID = 4578764124


class FakeTracker:
    def __init__(self, summary):
        self.summary = summary
        self.calls = 0

    async def _exchange_cycle_summary(self, entry_ms, direction, **kwargs):
        self.calls += 1
        return self.summary

    def _price_close(self, a, b):
        return abs(a - b) <= 1e-9


class FakeClient:
    def __init__(self, orders=None, algo=None):
        self.orders = orders or {}
        self.algo = algo
        self.order_calls = []
        self.algo_calls = []

    async def futures_get_order(self, symbol=None, orderId=None):
        self.order_calls.append(int(orderId))
        order = self.orders.get(int(orderId))
        if order is None:
            raise RuntimeError("order not found")
        return order

    async def futures_get_algo_order(self, algoId=None):
        self.algo_calls.append(int(algoId))
        if self.algo is None:
            raise RuntimeError("algo not found")
        return self.algo


def classify(summary, orders=None, algo=None, *, tp1=0.006392, tp2=0.006392,
             is_reverse=False, mode=None, direction="SHORT", backstop_algo_id=None):
    client = FakeClient(orders, algo)
    order_mgr = SimpleNamespace(client=client, cfg=CFG)
    tracker = FakeTracker(summary)
    reason = asyncio.run(main._classify_stale_close_reason(
        CFG, tracker, order_mgr, LOG,
        pos=None, direction=direction, entry_ms=ENTRY_MS,
        tp1_price=tp1, tp2_price=tp2, is_reverse=is_reverse,
        mode=mode, backstop_algo_id=backstop_algo_id,
    ))
    return reason, client


def test_backstop_fill_labeled_sl():
    """Закрывающий филл с clientOrderId botsl_* — это SL, а не stale_close."""
    summary = {"exit_price": 0.00653, "close_order_ids": [BACKSTOP_ORDER_ID]}
    reason, client = classify(summary, {
        BACKSTOP_ORDER_ID: {"clientOrderId": "botsl_WLFIUSDT_short", "type": "MARKET"},
    })
    assert reason == "SL"
    assert client.order_calls == [BACKSTOP_ORDER_ID]


def test_backstop_algo_status_labeled_sl():
    """Даже без orderId филл объясняется статусом algo-ордера TRIGGERED."""
    summary = {"exit_price": 0.00653, "close_order_ids": []}
    reason, client = classify(
        summary, algo={"algoStatus": "TRIGGERED", "actualOrderId": BACKSTOP_ORDER_ID},
        backstop_algo_id=BACKSTOP_ALGO_ID,
    )
    assert reason == "SL"
    assert client.algo_calls == [BACKSTOP_ALGO_ID]


def test_unknown_fill_stays_stale():
    """Филл не от бота и не у TP-уровня — по-прежнему stale_close."""
    summary = {"exit_price": 0.00653, "close_order_ids": [111]}
    reason, _ = classify(summary, {111: {"clientOrderId": "x-Cb7ytekJabc"}})
    assert reason == "stale_close"


def test_open_backstop_not_labeled_sl():
    """Незапущенный (NEW) стоп не даёт SL: позицию закрыло что-то другое."""
    summary = {"exit_price": 0.00653, "close_order_ids": [111]}
    reason, _ = classify(
        summary, {111: {"clientOrderId": "x-Cb7ytekJabc"}},
        algo={"algoStatus": "NEW", "actualOrderId": None},
        backstop_algo_id=42,
    )
    assert reason == "stale_close"


def test_tp_fill_wins_over_backstop():
    """Выход ровно по TP1 остаётся TP1 (проверка TP идёт первой)."""
    summary = {"exit_price": 0.006392, "close_order_ids": [BACKSTOP_ORDER_ID]}
    reason, client = classify(summary, {
        BACKSTOP_ORDER_ID: {"clientOrderId": "botsl_WLFIUSDT_short"},
    })
    assert reason == "TP1"
    assert client.order_calls == []


def test_reverse_backstop_unchanged():
    """Reverse-ветка продолжает возвращать REVERSE_BACKSTOP."""
    summary = {"exit_price": 0.00653, "close_order_ids": [BACKSTOP_ORDER_ID]}
    reason, _ = classify(
        summary, algo={"algoStatus": "FINISHED", "actualOrderId": BACKSTOP_ORDER_ID},
        is_reverse=True, backstop_algo_id=BACKSTOP_ALGO_ID,
    )
    assert reason == "REVERSE_BACKSTOP"


def test_paper_mode_neutral():
    summary = {"exit_price": 0.00653, "close_order_ids": [BACKSTOP_ORDER_ID]}
    reason, _ = classify(summary, {
        BACKSTOP_ORDER_ID: {"clientOrderId": "botsl_WLFIUSDT_short"},
    }, mode="paper")
    assert reason == "paper_close"


def test_missing_order_lookup_does_not_raise():
    """Ордер уже недоступен (архив/лимит) — возвращаем stale_close без падения."""
    summary = {"exit_price": 0.00653, "close_order_ids": [999]}
    reason, _ = classify(summary, {})
    assert reason == "stale_close"
