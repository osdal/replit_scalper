"""Технические индикаторы без TA-Lib/pandas.

Чистый Python: EMA/SMA, RSI, ATR, ADX(+DI/-DI), MACD, свинги, структура
рынка, дивергенции, дневной VWAP/CVD по taker buy volume и разворотные свечи.
Все функции работают со списками и возвращают NaN там, где данных мало.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Optional

NAN = float("nan")


def _finite(x: float | None) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def sign(x: float, deadzone: float = 0.0) -> int:
    if not _finite(x):
        return 0
    if x > deadzone:
        return 1
    if x < -deadzone:
        return -1
    return 0


@dataclass
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int = 0
    quote_volume: float = 0.0
    taker_buy_base: float = 0.0
    taker_buy_quote: float = 0.0

    @classmethod
    def from_rest(cls, row: list[Any]) -> "Candle":
        """Binance /fapi/v1/klines: [openTime, o, h, l, c, v, closeTime, qv, n, takerBuyBase, takerBuyQuote, _]."""
        return cls(
            open_time=int(row[0]),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
            close_time=int(row[6]),
            quote_volume=float(row[7]),
            taker_buy_base=float(row[9]),
            taker_buy_quote=float(row[10]),
        )

    @classmethod
    def from_ws(cls, k: dict[str, Any]) -> "Candle":
        return cls(
            open_time=int(k["t"]),
            open=float(k["o"]),
            high=float(k["h"]),
            low=float(k["l"]),
            close=float(k["c"]),
            volume=float(k["v"]),
            close_time=int(k["T"]),
            quote_volume=float(k.get("q", 0.0) or 0.0),
            taker_buy_base=float(k.get("V", 0.0) or 0.0),
            taker_buy_quote=float(k.get("Q", 0.0) or 0.0),
        )


def sma(values: list[float], period: int) -> list[float]:
    n = len(values)
    out = [NAN] * n
    if period <= 0 or n < period:
        return out
    window_sum = sum(values[:period])
    out[period - 1] = window_sum / period
    for i in range(period, n):
        window_sum += values[i] - values[i - period]
        out[i] = window_sum / period
    return out


def ema(values: list[float], period: int) -> list[float]:
    """EMA с затравкой SMA(period) — как TA-Lib/стандартный Wilder-подход."""
    n = len(values)
    out = [NAN] * n
    if period <= 0 or n < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    k = 2.0 / (period + 1.0)
    prev = seed
    for i in range(period, n):
        prev = values[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def rsi(closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    out = [NAN] * n
    if period <= 0 or n <= period:
        return out
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains[i] = delta
        elif delta < 0:
            losses[i] = -delta
    avg_gain = sum(gains[1:period + 1]) / period
    avg_loss = sum(losses[1:period + 1]) / period

    def value(g: float, l: float) -> float:
        if l <= 0:
            return 100.0 if g > 0 else 50.0
        if g <= 0:
            return 0.0
        rs = g / l
        return 100.0 - 100.0 / (1.0 + rs)

    out[period] = value(avg_gain, avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i] = value(avg_gain, avg_loss)
    return out


def atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    out = [NAN] * n
    if period <= 0 or n <= period:
        return out
    tr = [0.0] * n
    tr[0] = highs[0] - lows[0]
    for i in range(1, n):
        tr[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
    prev = sum(tr[1:period + 1]) / period
    out[period] = prev
    for i in range(period + 1, n):
        prev = (prev * (period - 1) + tr[i]) / period
        out[i] = prev
    return out


def adx(
    highs: list[float], lows: list[float], closes: list[float], period: int = 14
) -> tuple[list[float], list[float], list[float]]:
    """Возвращает (ADX, +DI, -DI), Wilder smoothing."""
    n = len(closes)
    adx_out = [NAN] * n
    plus_di_out = [NAN] * n
    minus_di_out = [NAN] * n
    if period <= 0 or n <= period:
        return adx_out, plus_di_out, minus_di_out

    tr = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0
        tr[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )

    tr_s = sum(tr[1:period + 1])
    plus_s = sum(plus_dm[1:period + 1])
    minus_s = sum(minus_dm[1:period + 1])

    def di_values(tr_sum: float, p_sum: float, m_sum: float) -> tuple[float, float, float]:
        if tr_sum <= 0:
            return 0.0, 0.0, 0.0
        pdi = 100.0 * p_sum / tr_sum
        mdi = 100.0 * m_sum / tr_sum
        total = pdi + mdi
        dx = 100.0 * abs(pdi - mdi) / total if total > 0 else 0.0
        return pdi, mdi, dx

    pdi, mdi, dx_val = di_values(tr_s, plus_s, minus_s)
    plus_di_out[period] = pdi
    minus_di_out[period] = mdi
    dx = [NAN] * n
    dx[period] = dx_val

    first_adx_idx = 2 * period - 1
    for i in range(period + 1, n):
        tr_s = tr_s - tr_s / period + tr[i]
        plus_s = plus_s - plus_s / period + plus_dm[i]
        minus_s = minus_s - minus_s / period + minus_dm[i]
        pdi, mdi, dx_val = di_values(tr_s, plus_s, minus_s)
        plus_di_out[i] = pdi
        minus_di_out[i] = mdi
        dx[i] = dx_val
        if i == first_adx_idx:
            adx_out[i] = sum(dx[period:first_adx_idx + 1]) / period
        elif i > first_adx_idx:
            adx_out[i] = (adx_out[i - 1] * (period - 1) + dx_val) / period
    return adx_out, plus_di_out, minus_di_out


def macd(
    closes: list[float], fast: int = 12, slow: int = 26, signal_period: int = 9
) -> tuple[list[float], list[float], list[float]]:
    """MACD (line, signal, hist)."""
    n = len(closes)
    macd_out = [NAN] * n
    signal_out = [NAN] * n
    hist_out = [NAN] * n
    if n < slow:
        return macd_out, signal_out, hist_out
    fast_e = ema(closes, fast)
    slow_e = ema(closes, slow)
    valid_start = slow - 1
    for i in range(valid_start, n):
        if _finite(fast_e[i]) and _finite(slow_e[i]):
            macd_out[i] = fast_e[i] - slow_e[i]
    macd_valid = macd_out[valid_start:]
    sig_valid = ema(macd_valid, signal_period)
    for j, val in enumerate(sig_valid):
        signal_out[valid_start + j] = val
    for i in range(n):
        if _finite(macd_out[i]) and _finite(signal_out[i]):
            hist_out[i] = macd_out[i] - signal_out[i]
    return macd_out, signal_out, hist_out


def find_swings(
    highs: list[float], lows: list[float], left: int = 2, right: int = 2
) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Подтверждённые свинги: пик/впадина подтверждается right барами справа."""
    n = len(highs)
    swing_highs: list[tuple[int, float]] = []
    swing_lows: list[tuple[int, float]] = []
    if left < 0 or right < 0 or n <= left + right:
        return swing_highs, swing_lows
    for i in range(left, n - right):
        left_highs = highs[i - left:i]
        right_highs = highs[i + 1:i + right + 1]
        if highs[i] > max(left_highs) and highs[i] > max(right_highs):
            swing_highs.append((i, highs[i]))
        left_lows = lows[i - left:i]
        right_lows = lows[i + 1:i + right + 1]
        if lows[i] < min(left_lows) and lows[i] < min(right_lows):
            swing_lows.append((i, lows[i]))
    return swing_highs, swing_lows


def market_structure(
    highs: list[float],
    lows: list[float],
    left: int = 2,
    right: int = 2,
    tolerance_pct: float = 0.0,
) -> dict[str, Any]:
    swing_highs, swing_lows = find_swings(highs, lows, left, right)
    high_dir = 0
    low_dir = 0
    high_label = "n/a"
    low_label = "n/a"
    if len(swing_highs) >= 2:
        prev = swing_highs[-2][1]
        last = swing_highs[-1][1]
        tol = abs(prev) * tolerance_pct / 100.0
        if last > prev + tol:
            high_dir = 1
            high_label = "HH"
        elif last < prev - tol:
            high_dir = -1
            high_label = "LH"
        else:
            high_label = "EQH"
    if len(swing_lows) >= 2:
        prev = swing_lows[-2][1]
        last = swing_lows[-1][1]
        tol = abs(prev) * tolerance_pct / 100.0
        if last > prev + tol:
            low_dir = 1
            low_label = "HL"
        elif last < prev - tol:
            low_dir = -1
            low_label = "LL"
        else:
            low_label = "EQL"
    dirs = []
    if len(swing_highs) >= 2:
        dirs.append(high_dir)
    if len(swing_lows) >= 2:
        dirs.append(low_dir)
    score = sum(dirs) / len(dirs) if dirs else 0.0
    if high_dir == 1 and low_dir == 1:
        label = "HH/HL"
    elif high_dir == -1 and low_dir == -1:
        label = "LH/LL"
    elif high_dir or low_dir:
        label = "mixed"
    else:
        label = "insufficient"
    return {
        "label": label,
        "high_label": high_label,
        "low_label": low_label,
        "score": clamp(score, -1.0, 1.0),
        "swing_highs": swing_highs[-3:],
        "swing_lows": swing_lows[-3:],
    }


def detect_divergence(
    highs: list[float],
    lows: list[float],
    indicator: list[float],
    left: int = 2,
    right: int = 2,
    min_price_diff_pct: float = 0.0,
) -> dict[str, Any]:
    """Дивергенция цены и индикатора по двум последним подтверждённым свингам."""
    swing_highs, swing_lows = find_swings(highs, lows, left, right)
    bullish = False
    bearish = False
    details: dict[str, Any] = {}
    if len(swing_highs) >= 2:
        i1, p1 = swing_highs[-2]
        i2, p2 = swing_highs[-1]
        ind1 = indicator[i1] if i1 < len(indicator) else NAN
        ind2 = indicator[i2] if i2 < len(indicator) else NAN
        if _finite(ind1) and _finite(ind2):
            min_diff = abs(p1) * min_price_diff_pct / 100.0
            if p2 > p1 + min_diff and ind2 < ind1:
                bearish = True
                details["bearish"] = {
                    "price_idx": [i1, i2],
                    "price": [p1, p2],
                    "indicator": [ind1, ind2],
                }
    if len(swing_lows) >= 2:
        i1, p1 = swing_lows[-2]
        i2, p2 = swing_lows[-1]
        ind1 = indicator[i1] if i1 < len(indicator) else NAN
        ind2 = indicator[i2] if i2 < len(indicator) else NAN
        if _finite(ind1) and _finite(ind2):
            min_diff = abs(p1) * min_price_diff_pct / 100.0
            if p2 < p1 - min_diff and ind2 > ind1:
                bullish = True
                details["bullish"] = {
                    "price_idx": [i1, i2],
                    "price": [p1, p2],
                    "indicator": [ind1, ind2],
                }
    return {"bullish": bullish, "bearish": bearish, "details": details}


def detect_reversal_candle(
    candles: list[Candle],
    volume_ma_period: int = 20,
    volume_mult: float = 1.0,
    wick_mult: float = 2.0,
) -> Optional[dict[str, Any]]:
    """Разворотная свеча (поглощение или длинный хвост) с объёмом выше среднего."""
    if len(candles) < 2:
        return None
    cur = candles[-1]
    prev = candles[-2]
    start = max(0, len(candles) - 1 - volume_ma_period)
    prior = candles[start:-1]
    avg_vol = sum(c.volume for c in prior) / len(prior) if prior else 0.0
    if avg_vol <= 0 or cur.volume <= avg_vol * volume_mult:
        return None
    rng = cur.high - cur.low
    if rng <= 0:
        return None
    body = abs(cur.close - cur.open)
    upper = cur.high - max(cur.open, cur.close)
    lower = min(cur.open, cur.close) - cur.low
    bullish_engulf = (
        cur.close > cur.open
        and prev.close < prev.open
        and cur.open <= prev.close
        and cur.close >= prev.open
    )
    bearish_engulf = (
        cur.close < cur.open
        and prev.close > prev.open
        and cur.open >= prev.close
        and cur.close <= prev.open
    )
    hammer = (
        lower >= max(body * wick_mult, rng * 0.5)
        and cur.close >= cur.low + rng * 0.6
    )
    shooting = (
        upper >= max(body * wick_mult, rng * 0.5)
        and cur.close <= cur.low + rng * 0.4
    )
    if bullish_engulf or hammer:
        return {
            "direction": "UP",
            "pattern": "bullish_engulfing" if bullish_engulf else "hammer",
            "volume": cur.volume,
            "avg_volume": avg_vol,
        }
    if bearish_engulf or shooting:
        return {
            "direction": "DOWN",
            "pattern": "bearish_engulfing" if bearish_engulf else "shooting_star",
            "volume": cur.volume,
            "avg_volume": avg_vol,
        }
    return None


def daily_vwap_cvd(
    candles: list[Candle], day_start_ms: int
) -> dict[str, Any]:
    """VWAP и CVD с 00:00 UTC из 15m-свечей (включая текущую незакрытую)."""
    todays = [c for c in candles if c.open_time >= day_start_ms]
    if not todays:
        return {
            "vwap": None,
            "cvd": None,
            "delta": None,
            "volume": 0.0,
            "candles": 0,
        }
    pv = 0.0
    vol = 0.0
    delta = 0.0
    for c in todays:
        typical = (c.high + c.low + c.close) / 3.0
        pv += typical * c.volume
        vol += c.volume
        delta += 2.0 * c.taker_buy_base - c.volume
    last = todays[-1]
    last_delta = 2.0 * last.taker_buy_base - last.volume
    return {
        "vwap": (pv / vol) if vol > 0 else None,
        "cvd": delta,
        "delta": last_delta,
        "volume": vol,
        "candles": len(todays),
    }


def percentile_nearest(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return NAN
    if len(sorted_values) == 1:
        return sorted_values[0]
    q = clamp(q, 0.0, 1.0)
    idx = int(round((len(sorted_values) - 1) * q))
    return sorted_values[idx]


def safe_last(values: list[float]) -> float:
    return values[-1] if values else NAN


def safe_prev(values: list[float], offset: int = 1) -> float:
    idx = len(values) - 1 - offset
    return values[idx] if 0 <= idx < len(values) else NAN
