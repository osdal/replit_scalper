#!/usr/bin/env python3
"""При chain_mode=x2 ATR-пересчёт SL/TP в main не должен перетирать strategy.py.

Parity-тест: при chain_mode="off" _apply_preset_atr_sl_tp воспроизводит
оригинальную inline-логику main.py (~4430-4458).
"""
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BOT = os.path.join(ROOT, "bot")
for p in (ROOT, BOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import pandas as pd  # noqa: E402

from config import Config  # noqa: E402
from preset_config import get_preset_config  # noqa: E402
from strategy import Signal, _calc_atr_sl_tp  # noqa: E402
from main import _apply_preset_atr_sl_tp  # noqa: E402

PRESET = "macd_hist_trend_long"  # tp=1.5 sl=0.5
ATR = 0.000614                    # ненулевой ATR
ENTRY = 0.11009
SL_PCT = 0.5
TAKER = 0.05
MAKER = 0.02
ADDON_PER_10 = 0.02
FEE_ADDON_PCT = TAKER + MAKER + ADDON_PER_10 * 10.0  # 0.27


def make_signal(direction="SHORT", entry=ENTRY, atr=ATR, preset=PRESET):
    # Уровни как из strategy.py при x2 (sl_pct + fee_addon), чтобы проверить,
    # что main.py их не затирает. Для off-паритета уровни пересчитаются.
    if direction == "LONG":
        sl = round(entry * (1 - SL_PCT / 100), 8)
        tp = round(entry * (1 + FEE_ADDON_PCT / 100), 8)
    else:
        sl = round(entry * (1 + SL_PCT / 100), 8)
        tp = round(entry * (1 - FEE_ADDON_PCT / 100), 8)
    return Signal(
        direction=direction, entry_price=entry, sl_price=sl, tp1_price=tp,
        tp2_price=tp, timestamp=pd.Timestamp("2026-12-01 00:00:00"),
        preset=preset, atr=atr,
    )


def make_cfg(chain_mode):
    return Config(
        symbol="ENAUSDT", timeframe="5m", leverage=75, risk_pct=1.0,
        sl_pct=SL_PCT, tp1_pct=1.0, tp1_close_pct=100.0, tp2_pct=1.0,
        ema_fast=9, ema_slow=21, volume_ma_period=20, volume_multiplier=1.6,
        mode="live", auto_mode=False, backtest_start="", backtest_end="",
        paper_balance=1000.0, log_file="",
        use_fixed_tp_sl=False, chain_mode=chain_mode,
        taker_fee_pct=TAKER, maker_fee_pct=MAKER,
        chain_addon_per_10usd=ADDON_PER_10, atr_tp_multiplier=2.0,
    )


def original_main_override(cfg, signal):
    """Копия ОРИГИНАЛЬНОЙ inline-логики main.py ~4430-4458 (без x2-гарда)."""
    s = Signal(**{**signal.__dict__})
    preset_cfg = get_preset_config(s.preset)
    if not preset_cfg.get("tp"):
        return s
    tp_pct = preset_cfg["tp"]
    sl_pct = preset_cfg.get("sl", cfg.sl_pct)
    atr_abs = getattr(s, "atr", 0) or 0
    if s.direction == "LONG":
        mult = getattr(cfg, "atr_tp_multiplier_long", None) or getattr(cfg, "atr_tp_multiplier", 2.0)
    else:
        mult = getattr(cfg, "atr_tp_multiplier_short", None) or getattr(cfg, "atr_tp_multiplier", 2.0)
    dynamic_sl, dynamic_tp = _calc_atr_sl_tp(s.entry_price, atr_abs, sl_pct, tp_pct, tp_multiplier=mult)
    tp2_mult = getattr(cfg, "atr_tp2_multiplier", 0.0) or 0.0
    dynamic_tp2 = tp2_mult * dynamic_sl if tp2_mult > 0 and dynamic_sl > 0 else dynamic_tp
    sl_dist = s.entry_price * dynamic_sl / 100
    tp_dist = s.entry_price * dynamic_tp / 100
    tp2_dist = s.entry_price * dynamic_tp2 / 100
    if s.direction == "LONG":
        s.sl_price = round(s.entry_price - sl_dist, 8)
        s.tp1_price = round(s.entry_price + tp_dist, 8)
        s.tp2_price = round(s.entry_price + tp2_dist, 8)
    else:
        s.sl_price = round(s.entry_price + sl_dist, 8)
        s.tp1_price = round(s.entry_price - tp_dist, 8)
        s.tp2_price = round(s.entry_price - tp2_dist, 8)
    return s


class TestX2NoAtrOverride(unittest.TestCase):
    def test_x2_with_nonzero_atr_keeps_sl_pct_and_fee_addon_tp(self):
        for direction in ("LONG", "SHORT"):
            cfg = make_cfg("fee_addon_x2")
            s = make_signal(direction=direction, atr=ATR)
            orig = (s.sl_price, s.tp1_price, s.tp2_price)
            applied = _apply_preset_atr_sl_tp(cfg, s)
            self.assertFalse(applied, "x2 не должен применять ATR-пересчёт")
            self.assertEqual((s.sl_price, s.tp1_price, s.tp2_price), orig)
            # SL = sl_pct = 0.5% от цены сигнала
            if direction == "LONG":
                sl_dist = (s.entry_price - s.sl_price) / s.entry_price
                tp_dist = (s.tp1_price - s.entry_price) / s.entry_price
            else:
                sl_dist = (s.sl_price - s.entry_price) / s.entry_price
                tp_dist = (s.entry_price - s.tp1_price) / s.entry_price
            self.assertAlmostEqual(sl_dist, SL_PCT / 100.0, places=5)
            self.assertAlmostEqual(tp_dist, FEE_ADDON_PCT / 100.0, places=5)
            self.assertAlmostEqual(FEE_ADDON_PCT, 0.27, places=9)

    def test_off_parity_with_original_main(self):
        cfg = make_cfg("off")
        for direction in ("LONG", "SHORT"):
            base = make_signal(direction=direction, atr=ATR)
            expected = original_main_override(cfg, base)
            s = make_signal(direction=direction, atr=ATR)
            applied = _apply_preset_atr_sl_tp(cfg, s)
            self.assertTrue(applied)
            self.assertEqual(
                (s.sl_price, s.tp1_price, s.tp2_price),
                (expected.sl_price, expected.tp1_price, expected.tp2_price),
            )


if __name__ == "__main__":
    unittest.main()
