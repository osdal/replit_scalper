"""Тесты экспериментального режима chain_mode="fee_addon_x2".

Запуск: cd bot && python -m pytest tests/test_chain_x2.py -q

Проверяем:
* x2-формула включается ТОЛЬКО с 5-й ноги (step >= 4); ноги 1–4 — обычная
  unified-логика TP/SL/комиссий, как в chain_mode=off;
* размеры ПОЗИЦИЙ на x2-ногах: |S_total_{k+1}| = 2 x |S_total_k| без конфиг-капа;
  ордер q = S_total_{k+1} - N;
* TP: комиссии (taker вход + maker TP) + addon на нотионал ПОЗИЦИИ +
  накопленный убыток; прибыль на TP = addon x нотионал позиции;
* отсутствие форсированного tp1_close_pct=100 для x2;
* авто-сброс chain_mode в off при закрытии цикла (YAML + cfg);
* лимит глубины max_chain_legs (по умолчанию 4 ноги = chain_max_steps 3);
* что остальные символы (chain_mode=off) не затронуты.
"""
import asyncio
import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import chain_max_steps, chain_mode_x2, chain_step_is_x2  # noqa: E402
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
        chain_addon_per_10usd=0.02,
        taker_fee_pct=0.05,
        maker_fee_pct=0.02,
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
    assert chain_max_steps(cfg) == 3  # по умолчанию max_chain_legs=4 (3 шага)


def test_depth_limit_from_max_chain_legs():
    assert chain_mode_x2(make_cfg()) is True
    assert chain_max_steps(make_cfg()) == 3
    # Старые ключи chain_max_depth/reverse_chain_max игнорируются: лимит
    # задаётся max_chain_legs (ноги, включая исходную). <=0 = без лимита (-1).
    assert chain_max_steps(make_cfg(chain_max_depth=5, reverse_chain_max=10)) == 3
    assert chain_max_steps(make_cfg(max_chain_legs=1)) == 0
    assert chain_max_steps(make_cfg(max_chain_legs=2)) == 1
    assert chain_max_steps(make_cfg(max_chain_legs=4)) == 3
    assert chain_max_steps(make_cfg(max_chain_legs=0)) == -1
    assert chain_max_steps(make_cfg(max_chain_legs=-5)) == -1


# --------------------------------------------------------------------------
# 1b. x2 включается только с 5-й ноги; первые ноги — обычная логика
# --------------------------------------------------------------------------
def test_x2_threshold_starts_from_fifth_leg():
    cfg = make_cfg()
    # step — шаг, который main передаёт в order_manager: 0 для первого reverse
    # (2-я нога), затем 2 (3-я), 3 (4-я), 4 (5-я). Порог 4 = 5-я нога и далее.
    assert chain_step_is_x2(cfg, 0) is False
    assert chain_step_is_x2(cfg, 1) is False
    assert chain_step_is_x2(cfg, 2) is False
    assert chain_step_is_x2(cfg, 3) is False
    assert chain_step_is_x2(cfg, 4) is True   # 5-я нога
    assert chain_step_is_x2(cfg, 5) is True   # 6-я нога
    assert chain_step_is_x2(make_cfg(chain_mode="off"), 4) is False


def test_first_leg_uses_normal_sl_tp_even_in_x2():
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

    off = _make_signal(df, SimpleNamespace(chain_mode="off", **common),
                       "LONG", "macd_hist_trend_long")
    x2 = _make_signal(df, SimpleNamespace(chain_mode="fee_addon_x2", **common),
                      "LONG", "macd_hist_trend_long")
    # Первая нога — обычная: ATR-SL (1.5 * 5% = 7.5%) и обычный TP, не 0.27%.
    assert x2.sl_price == pytest.approx(off.sl_price)
    assert x2.tp1_price == pytest.approx(off.tp1_price)
    assert x2.sl_price == pytest.approx(100.0 * (1 - 7.5 / 100))
    assert x2.tp1_price != pytest.approx(100.0 * (1 + 0.27 / 100))


def test_config_x2_does_not_force_full_tp1_close(tmp_path):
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

    # x2 больше не затирает пользовательский частичный TP первой ноги.
    assert write("fee_addon_x2", 50).tp1_close_pct == 50.0
    assert write("off", 50).tp1_close_pct == 50.0


def test_reset_chain_mode_after_cycle_writes_yaml(tmp_path):
    import yaml as _yaml
    from config import load_config, reset_chain_mode_after_cycle

    p = tmp_path / "config_test.yaml"
    p.write_text(
        "symbol: TESTUSDT\n"
        "timeframe: 15m\n"
        "leverage: 10\n"
        "risk_pct: 1\n"
        "sl_pct: 0.5\n"
        "tp1_pct: 1\n"
        "tp1_close_pct: 100\n"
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
        "chain_mode: off\n",
        encoding="utf-8",
    )
    cfg = load_config(str(p))
    cfg.chain_mode = "fee_addon_x2"

    assert reset_chain_mode_after_cycle(cfg, str(p)) is True
    assert cfg.chain_mode == "off"
    assert (_yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("chain_mode") == "off"
    # Повторный вызов уже ничего не делает (режим off).
    assert reset_chain_mode_after_cycle(cfg, str(p)) is False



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


def test_position_not_capped_by_config():
    cfg = make_cfg()
    om = make_om(cfg)
    sizing = om._chain_x2_sizing(1.0, 30.0, 0.0, 0.0, "SHORT")
    assert sizing is not None
    T, S_total, q, f_in, f_out, p, w = sizing
    assert abs(S_total) == pytest.approx(60.0)   # 2 x 30, конфиг-кап не режет
    assert abs(q) == pytest.approx(90.0)         # 60 + |N| 30
    assert S_total == pytest.approx(-60.0)
    assert q == pytest.approx(-90.0)


def test_zero_position_returns_none():
    om = make_om(make_cfg())
    assert om._chain_x2_sizing(1.0, 0.0, 0.0, 0.0, "SHORT") is None


# --------------------------------------------------------------------------
# 3. Цепочка из 5 ног: позиции 10 → 20 → 40 → 80 → 160 USD
# --------------------------------------------------------------------------
def test_five_leg_chain_doubles_position_and_positive_tp():
    cfg = make_cfg()
    om = make_om(cfg)
    P = 1.0
    N = 10.0            # первая нога LONG $10
    nr = 0.0            # накопленный реализованный убыток цикла
    U = -0.10           # плавающий убыток открытой книги на триггере

    # Позиция после разворота = 2 x |S_total_k|. Ордер = позиция + |N|.
    expected_pos = [20.0, 40.0, 80.0, 160.0]
    expected_order = [30.0, 60.0, 120.0, 240.0]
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

    assert abs(N) == pytest.approx(160.0)   # пятая нога: позиция $160


# --------------------------------------------------------------------------
# 4. Лимита глубины НЕТ: любой шаг уходит в открытие новой ноги
# --------------------------------------------------------------------------
def test_no_depth_limit_any_step_opens_next_leg(monkeypatch):
    # Старые ключи в конфиге (chain_max_depth / reverse_chain_max) игнорируются.
    cfg = make_cfg(chain_max_depth=5, reverse_chain_max=10)
    om = make_om(cfg)
    calls = {}

    async def fake_chain(*args, **kwargs):
        calls.update(kwargs)
        return "OPENED"

    monkeypatch.setattr(om, "_open_reverse_position_chain", fake_chain)

    # step=999 — даже глубокий шаг НЕ отсекается guard'ом, уходит в открытие ноги.
    res = run(om.open_reverse_position(
        original_direction="LONG", original_entry=1.0, original_qty=10.0,
        sl_price=1.005, mode="live", net_position=10.0, net_realized=0.0,
        step=999,
    ))
    assert res == "OPENED"
    assert calls["step"] == 999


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
# backstop -> next leg: лимит глубины max_chain_legs (по умолчанию 4 ноги)
# --------------------------------------------------------------------------
def test_backstop_chain_depth_limit():
    # Лимит глубины — max_chain_legs (по умолчанию 4 ноги = 3 шага); старые
    # ключи chain_max_depth/reverse_chain_max игнорируются.
    cfg = make_cfg(chain_max_depth=5, reverse_chain_max=10)
    assert chain_max_steps(cfg) == 3
    # main: `if chain_max < 0 or chain_step < chain_max` — следующая нога
    # открывается на шагах 0..2, на 4-й ноге (step=3) лимит достигнут.
    chain_max = chain_max_steps(cfg)
    assert [(chain_max < 0 or step < chain_max) for step in (0, 1, 2, 3, 10)] == [
        True, True, True, False, False
    ]
    # max_chain_legs=0 → -1 (без лимита): открываем на любом шаге.
    unlimited = chain_max_steps(make_cfg(max_chain_legs=0))
    assert unlimited == -1
    for step in (0, 3, 4, 5, 10, 999):
        assert (unlimited < 0 or step < unlimited) is True


def test_backstop_chain_cum_cap_uses_global_pct(monkeypatch):
    import main as bot_main

    cfg = make_cfg(chain_mode="fee_addon_x2")
    om = make_om(cfg)
    tracker = SimpleNamespace(position=SimpleNamespace(is_reverse=True,
                                                       reverse_chain_step=1))
    monkeypatch.setattr(bot_main, "_resolve_cum_loss_pct", lambda: 30.0)

    calls = {}

    class _Snap:
        hit = True
        def describe(self): return "cum_loss=1.6 threshold=1.5"

    async def fake_evaluate(symbol, order_mgr, trk, log, *, fresh, net_realized, unrealized):
        calls.update(symbol=symbol, fresh=fresh, net_realized=net_realized,
                     unrealized=unrealized, usd_cap=bot_main._CUM_CAP.usd_cap,
                     pct=bot_main._CUM_CAP.pct)
        return _Snap()

    monkeypatch.setattr(bot_main._CUM_CAP, "evaluate", fake_evaluate)

    blocked = run(bot_main._backstop_chain_cum_cap(cfg, om, tracker, LOG, -1.6))
    assert blocked is True                       # cap достигнут → next leg NOT opened
    assert calls["symbol"] == "TESTUSDT"
    assert calls["fresh"] is True
    assert calls["net_realized"] == pytest.approx(-1.6)
    assert calls["unrealized"] == 0.0
    # Единственный порог — глобальный % из дашборда, USD-капа больше нет.
    assert calls["pct"] == pytest.approx(30.0)
    assert calls["usd_cap"] == 0.0


def test_backstop_chain_cap_disabled_when_zero(monkeypatch):
    import main as bot_main

    cfg = make_cfg(chain_mode="fee_addon_x2")
    om = make_om(cfg)
    monkeypatch.setattr(bot_main, "_resolve_cum_loss_pct", lambda: 0.0)
    # pct=0 + usd_cap=0 → CumLossCap.enabled False → не блокирует
    assert run(bot_main._backstop_chain_cum_cap(
        cfg, om, SimpleNamespace(position=None), LOG, -999.0)) is False
    assert bot_main._CUM_CAP.usd_cap == 0.0
