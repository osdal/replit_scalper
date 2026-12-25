"""Структурированные условия отмены (invalidation) лимитного ручного ордера.

Claude в ответе на промпт ручного входа возвращает `invalidation_conditions`
в виде массива объектов:

    {"type": "close_below", "timeframe": "15m", "price": 30.60}
    {"type": "price_above", "timeframe": null,  "price": 31.20}

Бот проверяет их, пока лимитная заявка стоит на бирже и ждёт исполнения:
  * `close_below` / `close_above` — закрытие последней ЗАКРЫТОЙ свечи
    указанного таймфрейма строго ниже / выше price;
  * `price_below` / `price_above` — текущая рыночная цена <= / >= price.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

INVALIDATION_TIMEFRAMES = (
    "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d",
)
INVALIDATION_TYPES = ("close_below", "close_above", "price_below", "price_above")

_TYPE_ALIASES = {
    "close_below": "close_below",
    "candle_close_below": "close_below",
    "close_under": "close_below",
    "below_close": "close_below",
    "close_above": "close_above",
    "candle_close_above": "close_above",
    "close_over": "close_above",
    "above_close": "close_above",
    "price_below": "price_below",
    "price_under": "price_below",
    "market_price_below": "price_below",
    "current_price_below": "price_below",
    "below": "price_below",
    "price_above": "price_above",
    "price_over": "price_above",
    "market_price_above": "price_above",
    "current_price_above": "price_above",
    "above": "price_above",
}


def _parse_price(raw: Any) -> Optional[float]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip().replace(" ", "").replace("\u00a0", "").replace("$", "").replace(",", ".")
        if not cleaned:
            return None
        try:
            value = float(cleaned)
        except ValueError:
            return None
    else:
        return None
    if value != value or value in (float("inf"), float("-inf")) or value <= 0:
        return None
    return value


def normalize_invalidation_conditions(raw: Any) -> List[Dict[str, Any]]:
    """Приводит условия к каноническому виду, отбрасывая некорректные."""
    value = raw
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return []
        try:
            value = json.loads(s)
        except (TypeError, ValueError):
            return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        raw_type = str(item.get("type") or item.get("kind") or item.get("condition") or item.get("operator") or "")
        ctype = _TYPE_ALIASES.get(raw_type.strip().lower().replace(" ", "_").replace("-", "_"))
        if ctype is None:
            continue
        price = _parse_price(item.get("price", item.get("level", item.get("value"))))
        if price is None:
            continue
        if ctype.startswith("close_"):
            timeframe = str(item.get("timeframe") or item.get("tf") or item.get("interval") or "").strip().lower()
            if timeframe not in INVALIDATION_TIMEFRAMES:
                continue
        else:
            timeframe = None
        key = (ctype, timeframe, price)
        if key in seen:
            continue
        seen.add(key)
        out.append({"type": ctype, "timeframe": timeframe, "price": price})
        if len(out) >= 8:
            break
    return out


def latest_closed_close(df: Any) -> Optional[float]:
    """Close последней закрытой свечи из DataFrame get_recent_klines.

    Binance `klines` включают текущую незакрытую свечу последней строкой.
    Если у неё close_time в будущем — берём предыдущую строку; если последняя
    свеча уже закрыта (close_time <= now) — берём её. Если колонки close_time
    нет, считаем последнюю строку текущей и берём предпоследнюю.
    """
    if df is None:
        return None
    try:
        n = len(df)
    except Exception:
        return None
    if n <= 0:
        return None
    try:
        columns = getattr(df, "columns", [])
        if "close_time" in columns:
            ct = df["close_time"].iloc[-1]
            try:
                import pandas as pd

                ts = pd.Timestamp(ct)
                now = pd.Timestamp.now(tz="UTC")
                if ts.tzinfo is None:
                    ts = ts.tz_localize("UTC")
                if ts > now:
                    if n >= 2:
                        return float(df["close"].iloc[-2])
                    return None
                return float(df["close"].iloc[-1])
            except Exception:
                pass
        if n >= 2:
            return float(df["close"].iloc[-2])
        return float(df["close"].iloc[-1])
    except Exception:
        return None


def condition_matches(
    condition: Dict[str, Any],
    *,
    current_price: Optional[float] = None,
    closed_close: Optional[float] = None,
) -> bool:
    ctype = condition.get("type")
    price = _parse_price(condition.get("price"))
    if price is None:
        return False
    if ctype == "price_above":
        return current_price is not None and current_price >= price
    if ctype == "price_below":
        return current_price is not None and current_price <= price
    if ctype == "close_above":
        return closed_close is not None and closed_close > price
    if ctype == "close_below":
        return closed_close is not None and closed_close < price
    return False


def describe_condition(condition: Dict[str, Any]) -> str:
    ctype = condition.get("type")
    price = condition.get("price")
    tf = condition.get("timeframe")
    px = f"{price:g}" if isinstance(price, (int, float)) else str(price)
    if ctype == "close_below":
        return f"close {tf} below {px}"
    if ctype == "close_above":
        return f"close {tf} above {px}"
    if ctype == "price_below":
        return f"price below {px}"
    if ctype == "price_above":
        return f"price above {px}"
    return f"{ctype} {px}"


async def find_triggered_invalidation(
    conditions: Any,
    *,
    current_price: Optional[float],
    get_closed_close: Callable[[str], Awaitable[Optional[float]]],
    log: Optional[logging.Logger] = None,
) -> Optional[Dict[str, Any]]:
    """Возвращает первое сработавшее условие или None."""
    normalized = normalize_invalidation_conditions(conditions)
    if not normalized:
        return None
    for condition in normalized:
        closed_close: Optional[float] = None
        if condition["type"].startswith("close_"):
            try:
                closed_close = await get_closed_close(str(condition["timeframe"]))
            except Exception as exc:  # сеть/биржа — не отменяем по ошибке
                if log is not None:
                    log.debug(
                        f"[MANUAL] invalidation klines failed "
                        f"tf={condition['timeframe']}: {exc}"
                    )
                continue
        if condition_matches(condition, current_price=current_price, closed_close=closed_close):
            return condition
    return None
