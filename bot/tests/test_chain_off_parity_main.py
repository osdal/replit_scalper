"""chain_mode="off" ≡ main: TP/SL первой ноги, _reverse_sizing, cum_loss_cap, Config.

Эталон (_make_signal / _reverse_sizing / cum_cap) снят с `main` (код без
chain_*) в `tests/parity_main_chain_off.json`; см. внешний прогон
`python3 parity_check.py` на `main` vs ветке с chain_mode="off".

Запуск: cd bot && python -m pytest tests/test_chain_off_parity_main.py -q
"""
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from strategy import _make_signal  # noqa: E402
from order_manager import OrderManager  # noqa: E402
from cum_loss_cap import CumLossCap  # noqa: E402
from config import Config, chain_mode_x2, chain_max_steps  # noqa: E402

LOG = logging.getLogger("test-chain-off-parity")
SNAP = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "parity_main_chain_off.json"), encoding="utf-8"))

CFG = SimpleNamespace(
    symbol="TESTUSDT", sl_pct=0.5, tp1_pct=1.0, tp2_pct=1.0,
    preset_sl_pct=None, preset_tp_pct=None, use_fixed_tp_sl=False,
    atr_tp_multiplier=2.0, atr_tp_multiplier_long=None, atr_tp_multiplier_short=None,
    atr_tp2_multiplier=0.0, reverse_breakeven_pct=0.5, reverse_fee_buffer_pct=0.0,
    reverse_profit_pct=0.1, taker_fee_pct=0.05, maker_fee_pct=0.02,
    max_position_notional_usd=50.0, chain_addon_per_10usd=0.02,
    chain_mode="off", chain_max_depth=5, chain_loss_cap_usd=1.5, mode="live",
)

REQ = dict(symbol="TESTUSDT", timeframe="15m", leverage=10, risk_pct=1.0, sl_pct=0.5,
           tp1_pct=1.0, tp1_close_pct=50.0, tp2_pct=2.0, ema_fast=12, ema_slow=26,
           volume_ma_period=20, volume_multiplier=1.0, mode="live", auto_mode=False,
           backtest_start="2026-01-01", backtest_end="2026-02-01", paper_balance=1000.0,
           log_file="/tmp/x.log")

CHAIN_KEYS = {"chain_mode", "chain_max_depth", "chain_loss_cap_usd", "chain_addon_per_10usd"}


def _df(close, atr):
    return pd.DataFrame([{"close": close, "atr": atr}])


def _make_om(cfg):
    om = object.__new__(OrderManager)
    om.cfg = cfg
    om.log = LOG
    return om


# ---------- _make_signal (TP/SL первой ноги) ----------
def _make_signal_cases():
    cases = []
    for direction in ["LONG", "SHORT"]:
        for use_fixed in [False, True]:
            for close, atr in [(100.0, 5.0), (100.0, 0.0), (1.2345, 0.07),
                               (50000.0, 300.0), (0.001, 0.0001)]:
                cases.append((direction, use_fixed, close, atr))
    return cases


def test_make_signal_chain_off_identical_to_main():
    got = []
    for direction, use_fixed, close, atr in _make_signal_cases():
        cfg = SimpleNamespace(**{**vars(CFG), "use_fixed_tp_sl": use_fixed})
        s = _make_signal(_df(close, atr), cfg, direction, "macd_hist_trend_long")
        got.append({"direction": direction, "use_fixed": use_fixed, "close": close, "atr": atr,
                    "sl": s.sl_price, "tp1": s.tp1_price, "tp2": s.tp2_price, "entry": s.entry_price})
    assert got == SNAP["_make_signal"]


def test_make_signal_chain_off_equals_chain_unset():
    # chain_mode="off" ≡ отсутствие chain-полей (main)
    base = {k: v for k, v in vars(CFG).items() if k not in CHAIN_KEYS}
    s_off = _make_signal(_df(100.0, 5.0), SimpleNamespace(**{**base, "chain_mode": "off"}),
                         "LONG", "macd_hist_trend_long")
    s_unset = _make_signal(_df(100.0, 5.0), SimpleNamespace(**base),
                           "LONG", "macd_hist_trend_long")
    assert (s_off.sl_price, s_off.tp1_price, s_off.tp2_price) == \
           (s_unset.sl_price, s_unset.tp1_price, s_unset.tp2_price)
    assert chain_mode_x2(SimpleNamespace(**{**base, "chain_mode": "off"})) is False
    assert chain_mode_x2(SimpleNamespace(**base)) is False


def test_make_signal_chain_off_does_not_apply_x2_sl_tp():
    # dynamic_sl=sl_pct / TP=fees+addon ТОЛЬКО внутри chain_mode_x2
    s = _make_signal(_df(100.0, 5.0), CFG, "LONG", "macd_hist_trend_long")
    # обычный ATR-SL 1.5*atr_pct = 1.5*5% = 7.5%, не sl_pct=0.5%
    assert s.sl_price == pytest.approx(100.0 * (1 - 7.5 / 100))
    assert s.tp1_price == pytest.approx(100.0 * (1 + 15.0 / 100))  # 2xSL ATR (1.5*5%*2), не 0.27%


# ---------- _reverse_sizing ----------
def test_reverse_sizing_chain_off_identical_to_main():
    om = _make_om(CFG)
    got = []
    for P, N, nr, U, nd in [(1.0, 10.0, 0.0, 0.0, "SHORT"), (1.0, -10.0, -0.5, -0.1, "LONG"),
                            (100.0, 5.0, -0.3, -0.2, "SHORT"), (0.5, -8.0, -0.05, 0.0, "LONG"),
                            (1.0, 30.0, 0.0, 0.0, "SHORT"), (1.0, 10.0, -0.30, -0.20, "SHORT")]:
        for w in [None, 0.5, 0.3]:
            r = om._reverse_sizing(P, N, nr, U, nd, w_pct=w)
            got.append({"P": P, "N": N, "nr": nr, "U": U, "nd": nd, "w": w,
                        "res": None if r is None else list(r)})
    assert got == SNAP["_reverse_sizing"]


def test_reverse_sizing_chain_off_does_not_call_chain_x2():
    om = _make_om(CFG)
    called = {"x2": False}
    orig = om._chain_x2_sizing

    def spy(*a, **k):
        called["x2"] = True
        return orig(*a, **k)

    om._chain_x2_sizing = spy
    om._reverse_sizing(1.0, 10.0, 0.0, 0.0, "SHORT", w_pct=0.5)
    assert called["x2"] is False


# ---------- cum_loss_cap ----------
def test_cum_loss_cap_chain_off_identical_to_main():
    # usd_cap=0 (fee_addon_x2 выкл) ≡ main CumLossCap(pct=...)
    cap = CumLossCap(pct=5.0, min_interval_sec=0.0, interval_sec=0.0, clock=lambda: 1_000_000.0)
    assert cap.usd_cap == 0.0
    assert cap.enabled == SNAP["cum_cap"]["enabled"]
    assert cap.pct == SNAP["cum_cap"]["pct"]
    # в x2-выкл usd_cap не влияет на enabled при pct>0; при pct=0 и usd_cap=0 → выкл
    assert CumLossCap(pct=0.0, usd_cap=0.0, min_interval_sec=0.0, interval_sec=0.0,
                      clock=lambda: 1_000_000.0).enabled is False


def test_cum_loss_cap_chain_off_no_usd_threshold():
    cap = CumLossCap(pct=5.0, usd_cap=0.0, fixed_ref_usd=100.0, min_interval_sec=0.0,
                     interval_sec=0.0, clock=lambda: 1_000_000.0)

    class _Tracker:
        position = SimpleNamespace(is_reverse=True, reverse_chain_step=1, mode="live")
        def has_open_position(self): return True
        async def cycle_realized_net(self): return (-1.0, None, None)

    async def run():
        return await cap.evaluate("TESTUSDT", SimpleNamespace(), _Tracker(), LOG,
                                  fresh=True, net_realized=-1.0, unrealized=0.0)

    snap = asyncio.run(run())
    assert snap is not None
    # pct-лимит, не USD: threshold = ref*pct/100 = 100*5/100 = 5, не 0
    assert snap.threshold == pytest.approx(5.0)


# ---------- Config ----------
def test_config_chain_off_identical_to_main():
    c_off = asdict(Config(**{**REQ, "chain_mode": "off"}))
    c_unset = asdict(Config(**REQ))
    # chain_mode="off" + дефолты chain_* ≡ отсутствие chain-полей; остальные поля не меняются
    for k in CHAIN_KEYS - {"chain_mode"}:
        c_off.pop(k, None)
        c_unset.pop(k, None)
    c_unset.pop("chain_mode", None)   # main не имеет chain_mode; на ветке дефолт 'off'
    assert c_off["chain_mode"] == "off"
    assert {k: v for k, v in c_off.items() if k != "chain_mode"} == c_unset
    # tp1_close_pct НЕ принудительно 100 при off
    assert c_off["tp1_close_pct"] == 50.0
    assert chain_mode_x2(Config(**{**REQ, "chain_mode": "off"})) is False
    assert chain_max_steps(Config(**{**REQ, "chain_mode": "off"})) == c_off["reverse_chain_max"]
