"""Волатильностный гейт режима chain_mode="fee_addon_x2".

Запуск: cd bot && python -m pytest tests/test_chain_x2_vol.py -q

Идея гейта: x2 удваивает позицию на каждой ноге, а SL в fee_addon_x2
фиксирован (sl_pct, обычно 0.5%). Если ATR символа сопоставим с SL, стоп
стоит «в шуме»: серия стопов при удвоении даёт крупный убыток (ZEC #67693).
Гейт разрешает x2 только когда sl_pct >= X2_MAX_ATR_MULT * ATR(%).

Проверяем:
* расчёт ATR(%) по свечам (TR = max(H-L, |H-C_prev|, |L-C_prev|), Уайлдер);
* разрешение/запрет x2 по отношению sl/atr;
* fail-closed при неизвестном ATR;
* env X2_MAX_ATR_MULT: значение по умолчанию, override, 0 = гейт выключен.
"""
import logging
import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import X2_MAX_ATR_MULT_DEFAULT, x2_max_atr_mult  # noqa: E402
from order_manager import OrderManager  # noqa: E402

LOG = logging.getLogger("test-chain-x2-vol")


def make_cfg(**kw):
    base = dict(symbol="TESTUSDT", mode="live", chain_mode="fee_addon_x2",
                sl_pct=0.5, timeframe="5m", adx_period=14)
    base.update(kw)
    return SimpleNamespace(**base)


def make_om(cfg, atr_pct=None):
    om = object.__new__(OrderManager)
    om.cfg = cfg
    om.log = LOG
    om.client = object()          # не None → гейт включён
    om._last_x2_atr_pct = None
    om._last_x2_sl_atr_mult = None

    async def fake_atr():
        return atr_pct

    om._atr_pct_now = fake_atr
    return om


# --------------------------------------------------------------------------
# 1. ATR(%) по свечам
# --------------------------------------------------------------------------
def test_atr_pct_flat_range():
    # Каждый бар: H=101, L=99, C=100 → TR=2, ATR=2, ATR% = 2/100*100 = 2%.
    n = 20
    df = pd.DataFrame({
        "high": [101.0] * n,
        "low": [99.0] * n,
        "close": [100.0] * n,
    })
    val = OrderManager._atr_pct_from_df(df, 14)
    assert val == pytest.approx(2.0)


def test_atr_pct_includes_gaps():
    # Гэп: закрытие ушло на 10, следующий бар 100..110 → TR учитывает |H-C_prev|.
    df = pd.DataFrame({
        "high": [101.0, 110.0, 110.0],
        "low": [99.0, 100.0, 100.0],
        "close": [100.0, 10.0, 10.0],
    })
    val = OrderManager._atr_pct_from_df(df, 1)
    # period=1 → ATR = последний TR = max(10, |110-10|, |100-10|) = 100
    # close последнего бара = 10 → 100/10*100 = 1000%.
    assert val == pytest.approx(1000.0)


def test_atr_pct_not_enough_bars():
    df = pd.DataFrame({"high": [1.0, 2.0], "low": [0.5, 1.0], "close": [1.0, 1.5]})
    assert OrderManager._atr_pct_from_df(df, 14) is None


# --------------------------------------------------------------------------
# 2. Решение гейта
# --------------------------------------------------------------------------
def test_x2_allowed_when_sl_far_from_atr(monkeypatch):
    monkeypatch.delenv("X2_MAX_ATR_MULT", raising=False)
    # sl 0.5%, ATR 0.20% → sl/atr = 2.5 >= 2.0 — тихий символ, x2 можно.
    om = make_om(make_cfg(), atr_pct=0.20)
    import asyncio
    assert asyncio.run(om._x2_allowed_by_vol(4)) is True
    assert om._last_x2_atr_pct == pytest.approx(0.20)
    assert om._last_x2_sl_atr_mult == pytest.approx(2.5)


def test_x2_blocked_when_stop_inside_noise(monkeypatch):
    monkeypatch.delenv("X2_MAX_ATR_MULT", raising=False)
    # ZEC #67693: sl 0.5%, ATR ~0.34% → sl/atr ≈ 1.47 < 2.0 — x2 запрещён.
    om = make_om(make_cfg(), atr_pct=0.34)
    import asyncio
    assert asyncio.run(om._x2_allowed_by_vol(4)) is False
    assert om._last_x2_sl_atr_mult == pytest.approx(0.5 / 0.34, rel=1e-6)


def test_x2_blocked_when_atr_unknown(monkeypatch):
    monkeypatch.delenv("X2_MAX_ATR_MULT", raising=False)
    om = make_om(make_cfg(), atr_pct=None)
    import asyncio
    assert asyncio.run(om._x2_allowed_by_vol(4)) is False


def test_gate_disabled_by_env_zero(monkeypatch):
    monkeypatch.setenv("X2_MAX_ATR_MULT", "0")
    # ATR «шумный», но гейт выключен — x2 разрешён, замер не нужен.
    om = make_om(make_cfg(), atr_pct=0.50)
    import asyncio
    assert asyncio.run(om._x2_allowed_by_vol(4)) is True


# --------------------------------------------------------------------------
# 3. Парсинг env
# --------------------------------------------------------------------------
def test_x2_max_atr_mult_default(monkeypatch):
    monkeypatch.delenv("X2_MAX_ATR_MULT", raising=False)
    assert x2_max_atr_mult() == pytest.approx(X2_MAX_ATR_MULT_DEFAULT)


def test_x2_max_atr_mult_override(monkeypatch):
    monkeypatch.setenv("X2_MAX_ATR_MULT", "1.5")
    assert x2_max_atr_mult() == pytest.approx(1.5)
    monkeypatch.setenv("X2_MAX_ATR_MULT", "bad")
    assert x2_max_atr_mult() == pytest.approx(X2_MAX_ATR_MULT_DEFAULT)
    monkeypatch.setenv("X2_MAX_ATR_MULT", "-3")
    assert x2_max_atr_mult() == 0.0
