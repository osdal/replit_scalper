"""Проверка условий отмены (invalidation) лимитных ручных ордеров."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from manual_invalidation import (  # noqa: E402
    condition_matches,
    find_triggered_invalidation,
    latest_closed_close,
    normalize_invalidation_conditions,
)


def test_normalize_conditions_example():
    raw = [
        {"type": "close_below", "timeframe": "15m", "price": 30.60},
        {"type": "price_above", "timeframe": None, "price": 31.20},
    ]
    assert normalize_invalidation_conditions(raw) == [
        {"type": "close_below", "timeframe": "15m", "price": 30.6},
        {"type": "price_above", "timeframe": None, "price": 31.2},
    ]
    # JSON-строка из БД/API тоже принимается.
    assert normalize_invalidation_conditions('[{"type":"price_below","price":"30,5"}]') == [
        {"type": "price_below", "timeframe": None, "price": 30.5},
    ]
    # close_* без таймфрейма и мусор отбрасываются.
    assert normalize_invalidation_conditions([
        {"type": "close_below", "price": 10},
        {"type": "unknown", "price": 10},
        {"type": "price_above", "price": -1},
    ]) == []


def test_condition_matches():
    assert condition_matches({"type": "close_below", "timeframe": "15m", "price": 30.60}, closed_close=30.59)
    assert not condition_matches({"type": "close_below", "timeframe": "15m", "price": 30.60}, closed_close=30.60)
    assert condition_matches({"type": "price_above", "timeframe": None, "price": 31.20}, current_price=31.20)
    assert condition_matches({"type": "price_below", "timeframe": None, "price": 30.5}, current_price=30.4)


def test_latest_closed_close_picks_finished_candle():
    now = datetime.now(timezone.utc)
    df = pd.DataFrame({
        "open_time": [now - timedelta(minutes=30), now - timedelta(minutes=15)],
        "close": [30.5, 30.9],
        "close_time": [
            now - timedelta(minutes=15),
            now + timedelta(minutes=10),
        ],
    })
    assert latest_closed_close(df) == 30.5
    # Последняя свеча уже закрыта — берём её.
    df2 = df.copy()
    df2.loc[1, "close_time"] = now - timedelta(seconds=1)
    assert latest_closed_close(df2) == 30.9


def test_find_triggered_invalidation_example():
    conditions = [
        {"type": "close_below", "timeframe": "15m", "price": 30.60},
        {"type": "price_above", "timeframe": None, "price": 31.20},
    ]

    async def get_close(tf):
        assert tf == "15m"
        return 30.70

    # Закрытие 15m выше 30.60, цена ниже 31.20 — ничего не сработало.
    got = asyncio.run(find_triggered_invalidation(
        conditions, current_price=30.80, get_closed_close=get_close,
    ))
    assert got is None

    # Цена ушла выше 31.20 без касания лимита — отмена.
    got = asyncio.run(find_triggered_invalidation(
        conditions, current_price=31.25, get_closed_close=get_close,
    ))
    assert got == {"type": "price_above", "timeframe": None, "price": 31.2}

    async def get_close_low(tf):
        return 30.55

    got = asyncio.run(find_triggered_invalidation(
        conditions, current_price=30.80, get_closed_close=get_close_low,
    ))
    assert got == {"type": "close_below", "timeframe": "15m", "price": 30.6}
