"""Пока не исполнился/не отменён manual limit entry order, новые автоматические
входы по тому же символу запрещены (bot/order_manager.py::open_position).

Сценарий инцидента: ручной лимитный ордер (LONG, limit 97.44) ждал
исполнения, но параллельно открылась вторая нога (SHORT) — трекер ещё не
видел позицию, поэтому прежние гейты не сработали.

Запуск: cd bot && python -m pytest tests/test_manual_limit_pending_blocks_entry.py -q
"""
import asyncio
import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from order_manager import OrderManager  # noqa: E402

LOG = logging.getLogger("test-manual-limit-pending")


def run(coro):
    return asyncio.run(coro)


class FakeClient:
    def __init__(self):
        self.orders = []

    async def futures_create_order(self, **kw):
        self.orders.append(kw)
        return {"orderId": len(self.orders), "status": "FILLED"}


def make_om(client):
    cfg = SimpleNamespace(
        symbol="AAVEUSDT", mode="live", leverage=10,
        position_size_usd=0.0, position_size_pct=0.0, margin_pct=0.0,
        fixed_notional_usd=0.0, fixed_qty=0.1, fixed_risk_usd=0.0,
        risk_pct=1.0, sl_pct=0.5, tp1_pct=1.0, tp1_close_pct=100,
        use_fixed_tp_sl=True,
    )
    om = OrderManager(cfg, LOG, client=client)
    om._step_size = 0.01
    om._tick_size = 0.001
    om._price_precision = 3
    om._min_notional = 5.0
    om._max_qty = 1_000_000.0
    om._market_max_qty = 1_000_000.0

    async def balance(mode=None, force=False):
        return 100.0

    async def no_lev():
        return None

    async def real_qty(direction):
        return 0.0

    async def real_entry(direction):
        return 10.0

    async def place_all_orders(**kw):
        pass

    om.get_balance = balance
    om._set_leverage = no_lev
    om._get_real_position_qty = real_qty
    om._get_real_position_entry = real_entry
    om._place_all_orders = place_all_orders
    return om


def sig(direction="LONG", entry=10.0):
    return SimpleNamespace(
        direction=direction, entry_price=entry,
        sl_price=entry * 0.995, tp1_price=entry * 1.01,
        tp2_price=entry * 1.02,
    )


def test_pending_manual_limit_entry_blocks_new_entry():
    """manual_limit_entry_id установлен → open_position возвращает None,
    ордера на бирже не отправляется."""
    client = FakeClient()
    om = make_om(client)
    om.manual_limit_entry_id = 4242  # лимитный ордер уже на бирже, без позиции

    res = run(om.open_position(sig()))

    assert res is None
    assert client.orders == []
