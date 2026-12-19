# -*- coding: utf-8 -*-
"""Лимит глубины reverse-цепочки (max_chain_legs / MAX_CHAIN_LEGS).

Запуск: cd bot && python -m pytest tests/test_chain_depth_cap.py -q
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import chain_max_steps, max_chain_legs  # noqa: E402


def test_default_four_legs():
    assert max_chain_legs(SimpleNamespace()) == 4
    assert chain_max_steps(SimpleNamespace()) == 3


def test_legs_to_steps():
    # (ноги, шаги): 4 ноги = 3 реверса; 1 нога = валидный лимит 0 шагов;
    # <=0 ног = без лимита (-1).
    cases = ((1, 0), (2, 1), (3, 2), (4, 3), (5, 4), (10, 9), (0, -1), (-5, -1))
    for legs, steps in cases:
        cfg = SimpleNamespace(max_chain_legs=legs)
        assert max_chain_legs(cfg) == legs
        assert chain_max_steps(cfg) == steps


def test_main_gates_at_default():
    """Предикаты main.py при лимите 4 ноги (3 шага):
    - открыть следующую: `chain_max < 0 or chain_step < chain_max`;
    - лимит достигнут:   `chain_max >= 0 and chain_step >= chain_max`.
    На 4-й ноге (step=3) новая нога не открывается, цикл закрывается.
    """
    cm = chain_max_steps(SimpleNamespace(max_chain_legs=4))
    assert [cm < 0 or s < cm for s in range(5)] == [True, True, True, False, False]
    assert [cm >= 0 and s >= cm for s in range(5)] == [False, False, False, True, True]


def test_one_leg_limit_never_opens_reverse():
    cm = chain_max_steps(SimpleNamespace(max_chain_legs=1))
    assert cm == 0
    # уже на исходной ноге (step=0) лимит достигнут → реверс не открывается
    assert (cm < 0 or 0 < cm) is False
    assert (cm >= 0 and 0 >= cm) is True


def test_unlimited_opens_on_any_step():
    cm = chain_max_steps(SimpleNamespace(max_chain_legs=0))
    assert cm == -1
    for step in (0, 1, 3, 4, 10, 999):
        assert (cm < 0 or step < cm) is True
        assert (cm >= 0 and step >= cm) is False


def test_env_override(monkeypatch):
    monkeypatch.setenv("MAX_CHAIN_LEGS", "6")
    assert max_chain_legs(SimpleNamespace(max_chain_legs=4)) == 6
    assert chain_max_steps(SimpleNamespace(max_chain_legs=4)) == 5


def test_env_override_unlimited_and_invalid(monkeypatch):
    monkeypatch.setenv("MAX_CHAIN_LEGS", "0")
    assert chain_max_steps(SimpleNamespace(max_chain_legs=4)) == -1
    monkeypatch.setenv("MAX_CHAIN_LEGS", "abc")
    assert max_chain_legs(SimpleNamespace(max_chain_legs=4)) == 4


def test_config_dataclass_default():
    from config import Config

    req = dict(
        symbol="TESTUSDT", timeframe="15m", leverage=10, risk_pct=1.0,
        sl_pct=0.5, tp1_pct=1.0, tp1_close_pct=50.0, tp2_pct=2.0,
        ema_fast=12, ema_slow=26, volume_ma_period=20, volume_multiplier=1.0,
        mode="live", auto_mode=False, backtest_start="2026-01-01",
        backtest_end="2026-02-01", paper_balance=1000.0, log_file="/tmp/x.log",
    )
    cfg = Config(**req)
    assert cfg.max_chain_legs == 4
    assert chain_max_steps(cfg) == 3
