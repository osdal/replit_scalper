"""Тесты экспериментального режима chain_mode="fee_addon_x2".

Запуск: cd bot && python -m pytest tests/test_chain_x2.py -q

Проверяем:
* размеры ПОЗИЦИЙ: |S_total_{k+1}| = 2 x |S_total_k| с капом
  max_position_notional_usd; ордер q = S_total_{k+1} - N;
* TP: комиссии (taker вход + maker TP) + addon на нотионал ПОЗИЦИИ +
  накопленный убыток; прибыль на TP = addon x нотионал позиции;
* TP первой ноги = издержки + addon, SL = sl_pct, tp1_close_pct=100;
* 5-ног цепочку (позиции 10, 20, 40, 50, 50 USD) и положительный PnL на TP;
* остановку на глубине 5 (chain_max_depth=5 → максимум 4 шага);
* остановку по USD-лимиту $1.5 (chain_loss_cap_usd) при глобальном pct=0;
* что остальные символы (chain_mode=off) не затронуты.
"""
import asyncio
import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import chain_max_steps, chain_mode_x2  # noqa: E402
from cum_loss_cap import CumLossCap  # noqa: E402
from order_manager import OrderManager  # noqa: E402

LOG = logging.getLogger("test-chain-x2")


def run(coro):
    return asyncio.run(coro)


def make_cfg(**kw):
    base = dict(
        symbol="TESTUSDT",
        mode="live",
        chain_mode="fee_addon_x2",
        chain_max_depth=5,
        chain_loss_cap_usd=1.5,
        chain_addon_per_10usd=0.02,
        max_position_notional_usd=50.0,
        taker_fee_pct=0.05,
        maker_fee_pct=0.02,
        reverse_chain_max=10,
        sl_pct=0.5,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def make_om(cfg):
    """OrderManager без сетевого клиента: нужен только _chain_x2_sizing."""
    om = object.__new__(OrderManager)
    om.cfg = cfg
    om.log = LOG
    om.last_reverse_skip_reason = None
    return om


# --------------------------------------------------------------------------
# 1. Хелперы: режим и предел глубины
# --------------------------------------------------------------------------
def test_chain_mode_default_off():
    cfg = make_cfg(chain_mode="off")
    assert chain_mode_x2(cfg) is False
    assert chain_max_steps(cfg) == 10  # reverse_chain_max как раньше


def test_chain_max_depth_to_steps():
    cfg = make_cfg(chain_max_depth=5)
    assert chain_mode_x2(cfg) is True
    assert chain_max_steps(cfg) == 4  # 5 ног = 4 шага reverse
    assert chain_max_steps(make_cfg(chain_max_depth=0)) == 0


# --------------------------------------------------------------------------
# 1b. SL ПЕРВОЙ ноги фиксирован sl_pct (а не ATR), TP не меняется
# --------------------------------------------------------------------------
def test_first_leg_sl_fixed_to_sl_pct():
    import pandas as pd
    from strategy import _make_signal

    idx = pd.Timestamp("2026-11-30")
    df = pd.DataFrame([{
        "close": 100.0, "atr": 5.0, "rsi": 50.0, "macd": 0.0,
        "macd_signal": 0.0, "macd_hist": 0.0, "bb_upper": 101.0,
        "bb_middle": 100.0, "bb_lower": 99.0, "quote_volume": 1000.0,
    }], index=[idx])
    common = dict(
        sl_pct=0.5, tp1_pct=1.0, use_fixed_tp_sl=False,
        preset_sl_pct=None, preset_tp_pct=None, atr_tp_multiplier=2.0,
        atr_tp_multiplier_long=None, atr_tp_multiplier_short=None,
        atr_tp2_multiplier=0.0, mode="live",
        taker_fee_pct=0.05, maker_fee_pct=0.02, chain_addon_per_10usd=0.02,
    )

    x2 = _make_signal(df, SimpleNamespace(chain_mode="fee_addon_x2", **common),
                      "LONG", "macd_hist_trend_long")
    assert x2.sl_price == pytest.approx(100.0 * (1 - 0.5 / 100))
    # TP первой ноги = taker 0.05% + maker 0.02% + addon 0.02*10 = 0.27%.
    assert x2.tp1_price == pytest.approx(100.0 * (1 + 0.27 / 100))
    assert x2.tp2_price == pytest.approx(x2.tp1_price)

    x2s = _make_signal(df, SimpleNamespace(chain_mode="fee_addon_x2", **common),
                       "SHORT", "macd_hist_trend_long")
    assert x2s.sl_price == pytest.approx(100.0 * (1 + 0.5 / 100))
    assert x2s.tp1_price == pytest.approx(100.0 * (1 - 0.27 / 100))

    off = _make_signal(df, SimpleNamespace(chain_mode="off", **common),
                       "LONG", "macd_hist_trend_long")
    # Без x2 — прежний ATR-SL: 1.5 * (5/100) = 7.5%.
    assert off.sl_price == pytest.approx(100.0 * (1 - 7.5 / 100))


def test_config_x2_forces_full_tp1_close(tmp_path):
    from config import load_config

    def write(chain_mode, close_pct):
        p = tmp_path / f"{chain_mode}.yaml"
        p.write_text(
            "symbol: TESTUSDT\n"
            "timeframe: 15m\n"
            "leverage: 10\n"
            "risk_pct: 1\n"
            "sl_pct: 0.5\n"
            "tp1_pct: 1\n"
            f"tp1_close_pct: {close_pct}\n"
            "tp2_pct: 1\n"
            "ema_fast: 12\n"
            "ema_slow: 26\n"
            "volume_ma_period: 20\n"
            "volume_multiplier: 1.0\n"
            "mode: live\n"
            "auto_mode: false\n"
            "backtest_start: '2026-01-01'\n"
            "backtest_end: '2026-02-01'\n"
            "paper_balance: 1000\n"
            "log_file: /tmp/test.log\n"
            f"chain_mode: {chain_mode}\n",
            encoding="utf-8",
        )
        return load_config(str(p))

    assert write("fee_addon_x2", 50).tp1_close_pct == 100.0
    assert write("off", 50).tp1_close_pct == 50.0



# --------------------------------------------------------------------------
# 2. Сайзинг одной ноги: удвоение, кап, TP по комиссиям + addon + убыток
# --------------------------------------------------------------------------
def test_single_leg_doubles_position_and_tp_covers_cost():
    cfg = make_cfg()
    om = make_om(cfg)
    P, N, nr, U = 1.0, 10.0, -0.30, -0.20   # текущая позиция $10, убыток цикла 0.50
    sizing = om._chain_x2_sizing(P, N, nr, U, "SHORT")
    assert sizing is not None
    T, S_total, q, f_in, f_out, p, w = sizing

    pos = 20.0                              # 2 x |S_total_k| = 2 x 10
    order = pos + abs(N)                    # 20 + 10
    assert abs(S_total) * P == pytest.approx(pos)
    assert abs(q) * P == pytest.approx(order)
    assert q < 0                            # SHORT против LONG-книги
    assert S_total == pytest.approx(-pos)

    loss = 0.50
    fees = 0.0005 * order + 0.0002 * pos
    addon = (0.02 / 10.0) * pos
    exp_w = (loss + fees + addon) / pos
    assert w == pytest.approx(exp_w)
    assert T == pytest.approx(P * (1.0 - w))   # новый SHORT → TP ниже

    # На T цикл даёт ровно addon (издержки и убыток покрыты).
    cycle = nr + U + S_total * (T - P) - f_in * order - f_out * pos
    assert cycle == pytest.approx(addon)


def test_position_capped_at_max_notional():
    cfg = make_cfg(max_position_notional_usd=50.0)
    om = make_om(cfg)
    sizing = om._chain_x2_sizing(1.0, 30.0, 0.0, 0.0, "SHORT")
    assert sizing is not None
    T, S_total, q, f_in, f_out, p, w = sizing
    assert abs(S_total) == pytest.approx(50.0)   # 2 x 30 = 60 → кап 50
    assert abs(q) == pytest.approx(80.0)         # 50 + |N| 30
    assert S_total == pytest.approx(-50.0)
    assert q == pytest.approx(-80.0)


def test_zero_position_returns_none():
    om = make_om(make_cfg())
    assert om._chain_x2_sizing(1.0, 0.0, 0.0, 0.0, "SHORT") is None


# --------------------------------------------------------------------------
# 3. Цепочка из 5 ног: позиции 10 → 20 → 40 → 50 → 50 USD
# --------------------------------------------------------------------------
def test_five_leg_chain_doubles_position_and_positive_tp():
    cfg = make_cfg()
    om = make_om(cfg)
    P = 1.0
    N = 10.0            # первая нога LONG $10
    nr = 0.0            # накопленный реализованный убыток цикла
    U = -0.10           # плавающий убыток открытой книги на триггере

    # Позиция после разворота = 2 x |S_total_k|, кап $50. Ордер = позиция + |N|.
    expected_pos = [20.0, 40.0, 50.0, 50.0]
    expected_order = [30.0, 60.0, 90.0, 100.0]
    dirs = ["SHORT", "LONG", "SHORT", "LONG"]

    assert N == pytest.approx(10.0)   # первая нога
    for i, (pos, order, new_dir) in enumerate(
            zip(expected_pos, expected_order, dirs), start=1):
        sizing = om._chain_x2_sizing(P, N, nr, U, new_dir)
        assert sizing is not None, f"leg {i + 1}"
        T, S_total, q, f_in, f_out, p, w = sizing

        assert abs(S_total) * P == pytest.approx(pos), f"leg {i + 1} position"
        assert abs(q) * P == pytest.approx(order), f"leg {i + 1} order"
        assert (q > 0) == (new_dir == "LONG")
        assert S_total == pytest.approx(pos if new_dir == "LONG" else -pos)

        loss = max(0.0, -(nr + U))
        fees = 0.0005 * order + 0.0002 * pos
        addon = (0.02 / 10.0) * pos
        exp_w = (loss + fees + addon) / pos
        assert w == pytest.approx(exp_w), f"leg {i + 1} TP width"

        exp_T = P * (1.0 + w) if new_dir == "LONG" else P * (1.0 - w)
        assert T == pytest.approx(exp_T)

        # Прибыль на TP = addon x нотионал ПОЗИЦИИ (издержки и убыток покрыты).
        cycle = nr + U + S_total * (T - P) - f_in * order - f_out * pos
        assert cycle == pytest.approx(addon, abs=1e-9), f"leg {i + 1} cycle PnL"

        # Следующий шаг: нетто и накопленный реализованный убыток.
        N = S_total
        nr -= 0.05   # имитация реализованного убытка закрытой ноги

    assert abs(N) == pytest.approx(50.0)   # пятая нога: позиция $50


# --------------------------------------------------------------------------
# 4. Остановка на глубине 5 (chain_max_depth=5)
# --------------------------------------------------------------------------
def test_depth_limit_stops_at_five_legs():
    cfg = make_cfg(chain_max_depth=5)
    om = make_om(cfg)
    # step=3 → открывается 4-я reverse-нога (глубина 5) — guard пропускает.
    # step=4 → это уже 6-я нога, guard обязан вернуть None до сети.
    res = run(om.open_reverse_position(
        original_direction="LONG", original_entry=1.0, original_qty=10.0,
        sl_price=1.005, mode="live", net_position=10.0, net_realized=0.0,
        step=4,
    ))
    assert res is None
    assert om.last_reverse_skip_reason is None


# --------------------------------------------------------------------------
# 5. Остановка по USD-лимиту $1.5 (даже при глобальном pct=0)
# --------------------------------------------------------------------------
class FakeTracker:
    def __init__(self, net_realized, step=3, is_reverse=True):
        self.net_realized = net_realized
        self.position = SimpleNamespace(
            is_reverse=is_reverse, reverse_chain_step=step
        )

    def has_open_position(self):
        return True

    async def cycle_realized_net(self):
        return self.net_realized, self.net_realized, 0.0


class FakeOrderMgr:
    def __init__(self, upnl, wallet=48.0):
        self.upnl = upnl
        self.wallet = wallet

    async def get_unrealized_pnl(self, fresh=False):
        return self.upnl

    async def get_balance(self, mode=None, force=False):
        return self.wallet


def test_usd_cap_1_5_works_with_global_pct_zero():
    cap = CumLossCap(pct=0.0, usd_cap=1.5, interval_sec=0,
                     min_interval_sec=0)
    assert cap.enabled is True

    tr = FakeTracker(net_realized=-1.0)

    # 1.0 + 0.4 = 1.4 < 1.5 — не закрываем.
    snap = run(cap.evaluate("TESTUSDT", FakeOrderMgr(upnl=-0.4), tr, LOG))
    assert snap is not None
    assert snap.threshold == pytest.approx(1.5)
    assert snap.hit is False

    # 1.0 + 0.6 = 1.6 >= 1.5 — закрываем.
    cap2 = CumLossCap(pct=0.0, usd_cap=1.5, interval_sec=0,
                      min_interval_sec=0)
    snap = run(cap2.evaluate("TESTUSDT", FakeOrderMgr(upnl=-0.6), tr, LOG))
    assert snap is not None
    assert snap.hit is True
    assert snap.usd_cap == pytest.approx(1.5)
    assert "per-symbol" in snap.describe()


def test_global_pct_still_works_without_usd_cap():
    cap = CumLossCap(pct=5.0, interval_sec=0, min_interval_sec=0,
                     fixed_ref_usd=40.0)
    assert cap.usd_cap == 0.0
    tr = FakeTracker(net_realized=-1.4)
    snap = run(cap.evaluate("TESTUSDT", FakeOrderMgr(upnl=-0.6), tr, LOG))
    assert snap is not None
    assert snap.threshold == pytest.approx(2.0)   # 5% от 40
    assert snap.hit is True


# --------------------------------------------------------------------------
# backstop -> next leg: chain_max_steps (глубина 5) + chain_loss_cap_usd
# --------------------------------------------------------------------------
def test_backstop_chain_respects_chain_max_steps():
    # chain_max_steps для fee_addon_x2 = chain_max_depth - 1 = 4 (шаги 0..4, 5 ног).
    cfg = make_cfg(chain_max_depth=5, reverse_chain_max=99)
    assert chain_max_steps(cfg) == 4
    # в backstop `if chain_max <= 0 or chain_step < chain_max`:
    #   step=3 → 3<4 открываем 4-ю reverse-ногу; step=4 → 4<4 False, 6-я нога нет.
    chain_max = chain_max_steps(cfg)
    assert (chain_max <= 0 or 3 < chain_max) is True
    assert (chain_max <= 0 or 4 < chain_max) is False
    # reverse_chain_max игнорируется в x2
    assert chain_max_steps(make_cfg(chain_max_depth=5, reverse_chain_max=10)) == 4


def test_backstop_chain_respects_chain_loss_cap_usd(monkeypatch):
    import main as bot_main

    cfg = make_cfg(chain_mode="fee_addon_x2", chain_max_depth=5,
                   chain_loss_cap_usd=1.5, reverse_chain_max=99)
    om = make_om(cfg)
    tracker = SimpleNamespace(position=SimpleNamespace(is_reverse=True,
                                                       reverse_chain_step=1))
    monkeypatch.setattr(bot_main, "_resolve_cum_loss_pct", lambda: 0.0)

    calls = {}

    class _Snap:
        hit = True
        def describe(self): return "cum_loss=1.6 threshold=1.5"

    async def fake_evaluate(symbol, order_mgr, trk, log, *, fresh, net_realized, unrealized):
        calls.update(symbol=symbol, fresh=fresh, net_realized=net_realized,
                     unrealized=unrealized, usd_cap=bot_main._CUM_CAP.usd_cap)
        return _Snap()

    monkeypatch.setattr(bot_main._CUM_CAP, "evaluate", fake_evaluate)

    blocked = run(bot_main._backstop_chain_cum_cap(cfg, om, tracker, LOG, -1.6))
    assert blocked is True                       # cap достигнут → next leg NOT opened
    assert calls["symbol"] == "TESTUSDT"
    assert calls["fresh"] is True
    assert calls["net_realized"] == pytest.approx(-1.6)
    assert calls["unrealized"] == 0.0
    assert calls["usd_cap"] == pytest.approx(1.5)   # chain_loss_cap_usd для x2
    assert bot_main._CUM_CAP.usd_cap == pytest.approx(1.5)


def test_backstop_chain_loss_cap_disabled_when_zero(monkeypatch):
    import main as bot_main

    cfg = make_cfg(chain_mode="fee_addon_x2", chain_loss_cap_usd=0.0)
    om = make_om(cfg)
    monkeypatch.setattr(bot_main, "_resolve_cum_loss_pct", lambda: 0.0)
    # pct=0 + usd_cap=0 → CumLossCap.enabled False → не блокирует
    assert run(bot_main._backstop_chain_cum_cap(
        cfg, om, SimpleNamespace(position=None), LOG, -999.0)) is False
    assert bot_main._CUM_CAP.usd_cap == 0.0
