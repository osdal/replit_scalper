"""Скоринг тренда и вероятности разворота по закрытым свечам 4h/1h/15m.

Основной сигнал считается по закрытым 4h-свечам. Формирующаяся 4h-свеча
используется только в отдельном блоке `early` с preliminary=true.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Optional

from .indicators import (
    Candle,
    NAN,
    adx as calc_adx,
    atr as calc_atr,
    clamp,
    daily_vwap_cvd,
    detect_divergence,
    detect_reversal_candle,
    ema as calc_ema,
    find_swings,
    macd as calc_macd,
    market_structure,
    percentile_nearest,
    rsi as calc_rsi,
    safe_last,
    safe_prev,
    sign,
)


def _num(value: Any) -> float:
    try:
        v = float(value)
        return v if math.isfinite(v) else NAN
    except (TypeError, ValueError):
        return NAN


def _finite(x: Any) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(float(x))


def _round(x: Any, digits: int = 4) -> Optional[float]:
    if not _finite(x):
        return None
    return round(float(x), digits)


def _pct_change(prev: float, last: float) -> float:
    if not (_finite(prev) and _finite(last)) or prev == 0:
        return NAN
    return (last / prev - 1.0) * 100.0


def _day_start_ms(now_ms: int) -> int:
    dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    start = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
    return int(start.timestamp() * 1000)


def _iso(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _values(series: list[dict[str, Any]], field: str) -> list[float]:
    out: list[float] = []
    for item in series or []:
        if not isinstance(item, dict):
            continue
        v = _num(item.get(field))
        if math.isfinite(v):
            out.append(v)
    return out


def _long_share(item: dict[str, Any]) -> float:
    if not isinstance(item, dict):
        return NAN
    v = _num(item.get("longAccount"))
    if math.isfinite(v):
        return v
    ratio = _num(item.get("longShortRatio"))
    if math.isfinite(ratio) and ratio >= 0:
        return ratio / (1.0 + ratio)
    return NAN


def _oi_confirm_score(
    oi_series: list[dict[str, Any]],
    closes: list[float],
    lookback: int,
    thresholds: dict[str, Any],
) -> dict[str, Any]:
    oi_vals = _values(oi_series, "sumOpenInterest")
    if len(oi_vals) < 2 or len(closes) < lookback + 1:
        return {"score": 0.0, "oi_change_pct": None, "price_change_pct": None, "label": "no data"}
    n = min(lookback, len(oi_vals) - 1, len(closes) - 1)
    oi_chg = _pct_change(oi_vals[-1 - n], oi_vals[-1])
    price_chg = _pct_change(closes[-1 - n], closes[-1])
    dz = float(thresholds.get("change_deadzone_pct", 0.05))
    dp = sign(price_chg, dz)
    do = sign(oi_chg, dz)
    weak = float(thresholds.get("oi_weak_factor", 0.25))
    if dp > 0 and do > 0:
        score, label = 1.0, "OI rising with price"
    elif dp > 0 and do < 0:
        score, label = weak, "OI falling while price rising (short covering)"
    elif dp < 0 and do > 0:
        score, label = -1.0, "OI rising while price falling"
    elif dp < 0 and do < 0:
        score, label = -weak, "OI falling with price (long liquidation)"
    else:
        score, label = 0.0, "OI flat"
    return {
        "score": score,
        "oi_change_pct": _round(oi_chg, 4),
        "price_change_pct": _round(price_chg, 4),
        "label": label,
    }


def _cvd_score(
    candles_1h: list[Candle], lookback: int, thresholds: dict[str, Any]
) -> dict[str, Any]:
    recent = candles_1h[-lookback:] if lookback > 0 else candles_1h[-1:]
    vol = sum(c.volume for c in recent)
    delta = sum(2.0 * c.taker_buy_base - c.volume for c in recent)
    ratio = delta / vol if vol > 0 else 0.0
    scale = max(float(thresholds.get("cvd_ratio_scale", 0.10)), 1e-9)
    score = clamp(ratio / scale, -1.0, 1.0)
    return {"score": score, "ratio": _round(ratio, 6), "delta": _round(delta, 6), "volume": _round(vol, 6)}


def _taker_score(
    series: list[dict[str, Any]], thresholds: dict[str, Any], last_n: int = 3
) -> dict[str, Any]:
    vals = _values(series, "buySellRatio")
    if not vals:
        return {"score": 0.0, "ratio": None}
    window = vals[-last_n:]
    ratio = sum(window) / len(window)
    scale = max(float(thresholds.get("taker_ratio_scale", 0.10)), 1e-9)
    return {"score": clamp((ratio - 1.0) / scale, -1.0, 1.0), "ratio": _round(ratio, 6)}


def _trend_label(score: float, adx_val: float, atr_pct: float, thresholds: dict[str, Any]) -> str:
    adx_flat = float(thresholds.get("adx_flat", 20.0))
    adx_trend = float(thresholds.get("adx_trend", 25.0))
    atr_min = float(thresholds.get("atr_noise_min_pct", 0.08))
    strong = float(thresholds.get("score_strong", 50.0))
    weak = float(thresholds.get("score_weak", 20.0))
    if not _finite(adx_val) or not _finite(atr_pct) or adx_val < adx_flat or atr_pct < atr_min:
        return "FLAT"
    if score >= strong and adx_val >= adx_trend:
        return "STRONG_UP"
    if score >= weak:
        return "WEAK_UP"
    if score <= -strong and adx_val >= adx_trend:
        return "STRONG_DOWN"
    if score <= -weak:
        return "WEAK_DOWN"
    return "FLAT"


def _trend_strength(
    adx_val: float,
    plus_di: float,
    minus_di: float,
    atr_pct: float,
    cfg: dict[str, Any],
) -> float:
    if not (_finite(adx_val) and _finite(plus_di) and _finite(minus_di)):
        return 0.0
    t = cfg["thresholds"]
    w = cfg["weights"]["trend_strength"]
    lo = float(t.get("trend_strength_adx_min", 12.0))
    hi = float(t.get("trend_strength_adx_max", 50.0))
    adx_norm = clamp((adx_val - lo) / max(hi - lo, 1e-9), 0.0, 1.0)
    di_sum = plus_di + minus_di
    di_norm = abs(plus_di - minus_di) / di_sum if di_sum > 0 else 0.0
    strength = 100.0 * (
        float(w.get("adx", 0.8)) * adx_norm + float(w.get("di", 0.2)) * di_norm
    )
    atr_min = float(t.get("atr_noise_min_pct", 0.08))
    if _finite(atr_pct) and atr_pct < atr_min:
        strength *= 0.5
    return round(clamp(strength, 0.0, 100.0), 2)


def _add_rev(
    items: list[dict[str, Any]],
    weights: dict[str, Any],
    key: str,
    direction: str,
    signal: str,
    evidence: dict[str, Any],
) -> None:
    w = float(weights.get(key, 0.0) or 0.0)
    if w <= 0:
        return
    items.append(
        {
            "key": key,
            "weight": w,
            "direction": direction,
            "signal": signal,
            "evidence": evidence,
        }
    )


def _reversal_assessment(
    symbol_data: dict[str, Any],
    cfg: dict[str, Any],
    trend_dir: int,
) -> dict[str, Any]:
    ind = cfg["indicators"]
    thr = cfg["thresholds"]
    rw = cfg["weights"]["reversal"]
    items: list[dict[str, Any]] = []

    c1h: list[Candle] = symbol_data["closed_1h"]
    c15: list[Candle] = symbol_data["closed_15m"]
    closes_1h = [c.close for c in c1h]
    highs_1h = [c.high for c in c1h]
    lows_1h = [c.low for c in c1h]
    left = int(ind.get("swing_left", 2))
    right = int(ind.get("swing_right", 2))
    min_diff = float(thr.get("divergence_min_price_diff_pct", 0.05))

    # 1) RSI / MACD дивергенции на 1h
    rsi_1h = calc_rsi(closes_1h, int(ind.get("rsi_period", 14)))
    rsi_div = detect_divergence(highs_1h, lows_1h, rsi_1h, left, right, min_diff)
    if rsi_div["bullish"]:
        _add_rev(items, rw, "rsi_divergence_1h", "UP", "RSI bullish div 1h", rsi_div["details"].get("bullish", {}))
    if rsi_div["bearish"]:
        _add_rev(items, rw, "rsi_divergence_1h", "DOWN", "RSI bearish div 1h", rsi_div["details"].get("bearish", {}))

    macd_line, macd_sig, macd_hist = calc_macd(
        closes_1h,
        int(ind.get("macd_fast", 12)),
        int(ind.get("macd_slow", 26)),
        int(ind.get("macd_signal", 9)),
    )
    macd_div = detect_divergence(highs_1h, lows_1h, macd_hist, left, right, min_diff)
    if macd_div["bullish"]:
        _add_rev(items, rw, "macd_divergence_1h", "UP", "MACD bullish div 1h", macd_div["details"].get("bullish", {}))
    if macd_div["bearish"]:
        _add_rev(items, rw, "macd_divergence_1h", "DOWN", "MACD bearish div 1h", macd_div["details"].get("bearish", {}))

    # 2) ADX на 4h разворачивается вниз с уровня > 40
    adx_val = symbol_data["adx"]
    adx_prev = safe_prev(symbol_data["adx_series"], 1)
    level = float(thr.get("adx_turn_down_level", 40.0))
    plus_di = symbol_data["plus_di"]
    minus_di = symbol_data["minus_di"]
    if _finite(adx_val) and _finite(adx_prev) and adx_prev > level and adx_val < adx_prev:
        direction = "DOWN" if plus_di >= minus_di else "UP"
        _add_rev(
            items, rw, "adx_turn_down", direction, "ADX turns down >40 (4h)",
            {"adx_prev": _round(adx_prev, 3), "adx": _round(adx_val, 3)},
        )

    # 3) Пробой последнего подверждённого swing на 1h против тренда
    swing_highs, swing_lows = find_swings(highs_1h, lows_1h, left, right)
    last_close_1h = closes_1h[-1] if closes_1h else NAN
    if trend_dir > 0 and swing_lows and _finite(last_close_1h):
        sl_idx, sl_price = swing_lows[-1]
        if last_close_1h < sl_price:
            _add_rev(
                items, rw, "swing_break_1h", "DOWN", "1h swing low broken",
                {"swing_low": _round(sl_price, 6), "close": _round(last_close_1h, 6), "swing_idx": sl_idx},
            )
    elif trend_dir < 0 and swing_highs and _finite(last_close_1h):
        sh_idx, sh_price = swing_highs[-1]
        if last_close_1h > sh_price:
            _add_rev(
                items, rw, "swing_break_1h", "UP", "1h swing high broken",
                {"swing_high": _round(sh_price, 6), "close": _round(last_close_1h, 6), "swing_idx": sh_idx},
            )

    # 4) Перекос толпы: global vs top, разница растёт
    metrics = symbol_data["metrics"]
    global_series = metrics.get("global_1h") or metrics.get("global_4h") or []
    top_series = metrics.get("top_1h") or metrics.get("top_4h") or []
    g_shares = [v for v in (_long_share(x) for x in global_series) if math.isfinite(v)]
    t_shares = [v for v in (_long_share(x) for x in top_series) if math.isfinite(v)]
    if len(g_shares) >= 2 and len(t_shares) >= 2:
        n = min(len(g_shares), len(t_shares), 2)
        diff_now = (g_shares[-1] - t_shares[-1]) * 100.0
        diff_prev = (g_shares[-1 - n] - t_shares[-1 - n]) * 100.0
        delta = diff_now - diff_prev
        min_pct = float(ind.get("crowd_skew_min_pct", 2.0))
        delta_pct = float(ind.get("crowd_skew_delta_pct", 0.5))
        if diff_now >= min_pct and delta >= delta_pct:
            _add_rev(
                items, rw, "crowd_skew", "DOWN", "crowd skew long",
                {"global_long_pct": _round(g_shares[-1] * 100, 2), "top_long_pct": _round(t_shares[-1] * 100, 2),
                 "diff_pp": _round(diff_now, 2), "delta_pp": _round(delta, 2)},
            )
        elif diff_now <= -min_pct and delta <= -delta_pct:
            _add_rev(
                items, rw, "crowd_skew", "UP", "crowd skew short",
                {"global_long_pct": _round(g_shares[-1] * 100, 2), "top_long_pct": _round(t_shares[-1] * 100, 2),
                 "diff_pp": _round(diff_now, 2), "delta_pp": _round(delta, 2)},
            )

    # 5) Фандинг: экстремум относительно истории и смена знака
    premium = metrics.get("premium") or {}
    hist = metrics.get("funding_history") or []
    hist_sorted = sorted(
        [x for x in hist if isinstance(x, dict)],
        key=lambda x: _num(x.get("fundingTime")),
    )
    rates = [v for v in (_num(x.get("fundingRate")) for x in hist_sorted) if math.isfinite(v)]
    current_rate = _num(premium.get("lastFundingRate"))
    if not math.isfinite(current_rate) and rates:
        current_rate = rates[-1]
    min_abs = float(ind.get("funding_extreme_min_abs", 0.0005))
    q = float(ind.get("funding_extreme_quantile", 0.9))
    if math.isfinite(current_rate) and len(rates) >= 5:
        sorted_rates = sorted(rates)
        p90 = percentile_nearest(sorted_rates, q)
        p10 = percentile_nearest(sorted_rates, 1.0 - q)
        if current_rate > 0 and current_rate >= p90 and current_rate >= min_abs:
            _add_rev(
                items, rw, "funding_extreme", "DOWN", "funding extreme positive",
                {"rate": _round(current_rate, 8), "p90": _round(p90, 8), "p10": _round(p10, 8)},
            )
        elif current_rate < 0 and current_rate <= p10 and current_rate <= -min_abs:
            _add_rev(
                items, rw, "funding_extreme", "UP", "funding extreme negative",
                {"rate": _round(current_rate, 8), "p90": _round(p90, 8), "p10": _round(p10, 8)},
            )
    # Текущая ставка из premiumIndex — самая свежая; если она уже есть в
    # истории (совпадает с последней), не дублируем.
    recent_rates = list(rates)
    if math.isfinite(current_rate) and (
        not recent_rates or abs(recent_rates[-1] - current_rate) > 1e-12
    ):
        recent_rates.append(current_rate)
    if len(recent_rates) >= 2:
        prev_rate, last_rate = recent_rates[-2], recent_rates[-1]
        if prev_rate * last_rate < 0 and abs(last_rate) >= min_abs * 0.5:
            direction = "UP" if last_rate > 0 else "DOWN"
            _add_rev(
                items, rw, "funding_sign_flip", direction,
                f"funding sign flip {'-> positive' if last_rate > 0 else '-> negative'}",
                {"prev": _round(prev_rate, 8), "last": _round(last_rate, 8)},
            )

    # 6) OI-спайк на экстремуме цены + быстрое падение OI (ликвидации)
    oi_vals = _values(metrics.get("oi_1h", []), "sumOpenInterest")
    window = int(ind.get("oi_extreme_window", 12))
    if len(oi_vals) >= 4 and len(symbol_data["closed_1h"]) >= 4:
        oi_win = oi_vals[-window:]
        peak_idx = max(range(len(oi_win)), key=lambda i: oi_win[i])
        if 0 < peak_idx < len(oi_win) - 1:
            prev_val = oi_win[peak_idx - 1]
            peak_val = oi_win[peak_idx]
            last_val = oi_win[-1]
            spike_pct = _pct_change(prev_val, peak_val)
            drop_pct = _pct_change(peak_val, last_val)
            spike_thr = float(ind.get("oi_spike_pct", 5.0))
            drop_thr = float(ind.get("oi_drop_pct", -3.0))
            if _finite(spike_pct) and _finite(drop_pct) and spike_pct >= spike_thr and drop_pct <= drop_thr:
                recent_c = symbol_data["closed_1h"][-window:]
                hi = max(c.high for c in recent_c)
                lo = min(c.low for c in recent_c)
                last_close = recent_c[-1].close
                pos = (last_close - lo) / (hi - lo) if hi > lo else 0.5
                if pos >= 0.7:
                    _add_rev(
                        items, rw, "oi_spike_liquidation", "DOWN", "OI spike + drop (long liquidation)",
                        {"spike_pct": _round(spike_pct, 2), "drop_pct": _round(drop_pct, 2), "price_pos": _round(pos, 3)},
                    )
                elif pos <= 0.3:
                    _add_rev(
                        items, rw, "oi_spike_liquidation", "UP", "OI spike + drop (short liquidation)",
                        {"spike_pct": _round(spike_pct, 2), "drop_pct": _round(drop_pct, 2), "price_pos": _round(pos, 3)},
                    )

    # 7) Разворотная свеча 1h / 15m с объёмом выше среднего
    for tf, key, candles in (
        ("1h", "reversal_candle_1h", symbol_data["closed_1h"]),
        ("15m", "reversal_candle_15m", symbol_data["closed_15m"]),
    ):
        rev_candle = detect_reversal_candle(
            candles,
            int(ind.get("volume_ma_period", 20)),
            float(ind.get("reversal_volume_mult", 1.0)),
            float(ind.get("reversal_wick_mult", 2.0)),
        )
        if rev_candle:
            direction = rev_candle["direction"]
            _add_rev(
                items, rw, key, direction, f"reversal candle {tf} ({direction})", rev_candle,
            )

    # 8) ADX перегрет > 50
    overheated = float(thr.get("adx_overheated", 50.0))
    if _finite(adx_val) and adx_val > overheated:
        direction = "DOWN" if plus_di >= minus_di else "UP"
        _add_rev(
            items, rw, "adx_overheated", direction, "ADX>50 overheated",
            {"adx": _round(adx_val, 3)},
        )

    up_weight = sum(i["weight"] for i in items if i["direction"] == "UP")
    down_weight = sum(i["weight"] for i in items if i["direction"] == "DOWN")
    probability = int(round(min(100.0, up_weight + down_weight)))
    min_prob = float(thr.get("reversal_direction_min_probability", 15.0))
    if probability < min_prob or up_weight == down_weight:
        direction = "NONE"
    elif up_weight > down_weight:
        direction = "UP"
    else:
        direction = "DOWN"
    return {
        "probability": probability,
        "direction": direction,
        "items": items,
        "up_weight": round(up_weight, 2),
        "down_weight": round(down_weight, 2),
    }


def _analyze_state(
    symbol: str,
    now_ms: int,
    symbol_data: dict[str, Any],
    cfg: dict[str, Any],
    *,
    preliminary: bool,
) -> dict[str, Any]:
    ind = cfg["indicators"]
    thr = cfg["thresholds"]
    tw = cfg["weights"]["trend"]

    c4: list[Candle] = symbol_data["c4"]
    if len(c4) < int(cfg["service"]["min_bars"].get("4h", 205)):
        raise ValueError(f"not enough 4h candles: {len(c4)}")

    highs = [c.high for c in c4]
    lows = [c.low for c in c4]
    closes = [c.close for c in c4]
    volumes = [c.volume for c in c4]
    close = closes[-1]

    ema_periods = ind.get("ema_periods", [20, 50, 200])
    p20, p50, p200 = int(ema_periods[0]), int(ema_periods[1]), int(ema_periods[2])
    ema20_s = calc_ema(closes, p20)
    ema50_s = calc_ema(closes, p50)
    ema200_s = calc_ema(closes, p200)
    ema20 = safe_last(ema20_s)
    ema50 = safe_last(ema50_s)
    ema200 = safe_last(ema200_s)
    slope_bars = int(ind.get("ema_slope_bars", 3))
    ema50_prev = safe_prev(ema50_s, slope_bars)
    ema50_slope_pct = _pct_change(ema50_prev, ema50)

    adx_period = int(ind.get("adx_period", 14))
    adx_series, plus_di_series, minus_di_series = calc_adx(highs, lows, closes, adx_period)
    adx_val = safe_last(adx_series)
    plus_di = safe_last(plus_di_series)
    minus_di = safe_last(minus_di_series)

    atr_period = int(ind.get("atr_period", 14))
    atr_series = calc_atr(highs, lows, closes, atr_period)
    atr_val = safe_last(atr_series)
    atr_pct = (atr_val / close * 100.0) if _finite(atr_val) and close > 0 else NAN

    structure = market_structure(
        highs, lows,
        int(ind.get("swing_left", 2)),
        int(ind.get("swing_right", 2)),
        float(thr.get("structure_tolerance_pct", 0.02)),
    )

    # Дневной VWAP/CVD по 15m-свечам с 00:00 UTC (включая текущую формирующуюся 15m)
    daily_candles = list(symbol_data.get("c15_daily", []))
    daily = daily_vwap_cvd(daily_candles, _day_start_ms(now_ms))
    vwap = daily.get("vwap")
    vwap_diff_pct = _pct_change(vwap, close) if _finite(vwap) else NAN
    vwap_deadzone = float(thr.get("vwap_deadzone_pct", 0.05))
    vwap_score = float(sign(vwap_diff_pct, vwap_deadzone))

    # --- Блок 1: направление (4h) ---
    ema_parts = [
        float(sign(close - ema20)) if _finite(ema20) else 0.0,
        float(sign(ema20 - ema50)) if _finite(ema20) and _finite(ema50) else 0.0,
        float(sign(ema50 - ema200)) if _finite(ema50) and _finite(ema200) else 0.0,
    ]
    ema_stack_score = sum(ema_parts) / 3.0
    slope_thr = max(float(thr.get("ema_slope_threshold_pct", 0.5)), 1e-9)
    ema_slope_score = clamp(ema50_slope_pct / slope_thr, -1.0, 1.0) if _finite(ema50_slope_pct) else 0.0
    structure_score = float(structure["score"])

    # --- Блок 2: сила тренда (4h) ---
    adx_flat = float(thr.get("adx_flat", 20.0))
    adx_score_full = float(thr.get("adx_score_full", 35.0))
    if _finite(adx_val) and adx_val >= adx_flat and plus_di != minus_di:
        adx_dir = 1.0 if plus_di > minus_di else -1.0
        mag = clamp((adx_val - adx_flat) / max(adx_score_full - adx_flat, 1e-9), 0.0, 1.0)
        adx_score = adx_dir * mag
    else:
        adx_score = 0.0
    trend_strength = _trend_strength(adx_val, plus_di, minus_di, atr_pct, cfg)

    # --- Блок 3: подтверждение (4h/1h) ---
    metrics = symbol_data["metrics"]
    c1h: list[Candle] = symbol_data["closed_1h"]
    closes_1h = [c.close for c in c1h]
    look1 = int(ind.get("metrics_lookback_1h", 4))
    look4 = int(ind.get("metrics_lookback_4h", 3))
    oi_1 = _oi_confirm_score(metrics.get("oi_1h", []), closes_1h, look1, thr)
    oi_4 = _oi_confirm_score(metrics.get("oi_4h", []), closes, look4, thr)
    oi_parts = [x["score"] for x in (oi_1, oi_4) if x["label"] != "no data"]
    oi_score = sum(oi_parts) / len(oi_parts) if oi_parts else 0.0

    cvd = _cvd_score(c1h, look1, thr)
    taker_1 = _taker_score(metrics.get("taker_1h", []), thr)
    taker_4 = _taker_score(metrics.get("taker_4h", []), thr)
    taker_parts = [t["score"] for t in (taker_1, taker_4) if t["ratio"] is not None]
    taker_score = sum(taker_parts) / len(taker_parts) if taker_parts else 0.0
    cvd_score = clamp((cvd["score"] + taker_score) / 2.0, -1.0, 1.0)

    vol_period = int(ind.get("volume_ma_period", 20))
    if len(volumes) >= vol_period + 1:
        avg_prev_vol = sum(volumes[-1 - vol_period:-1]) / vol_period
        last_vol = volumes[-1]
        vol_ratio = last_vol / avg_prev_vol if avg_prev_vol > 0 else NAN
    else:
        vol_ratio = NAN
    vol_mult = float(thr.get("volume_confirm_mult", 1.0))
    vol_full = max(float(thr.get("volume_confirm_full_ratio", 1.5)), vol_mult + 1e-9)
    dir_hint = sign(ema_stack_score + structure_score + adx_score)
    if _finite(vol_ratio) and dir_hint != 0:
        vol_mag = clamp((vol_ratio - vol_mult) / max(vol_full - vol_mult, 1e-9), 0.0, 1.0)
        volume_score = float(dir_hint) * vol_mag
    else:
        volume_score = 0.0

    components = {
        "ema_stack": ema_stack_score,
        "ema_slope": ema_slope_score,
        "structure": structure_score,
        "vwap": vwap_score,
        "adx": adx_score,
        "oi": oi_score,
        "cvd": cvd_score,
        "volume": volume_score,
    }
    points = {k: round(float(tw.get(k, 0.0)) * float(v), 4) for k, v in components.items()}
    trend_score_raw = sum(points.values())
    trend_score = int(round(clamp(trend_score_raw, -100.0, 100.0)))

    trend = _trend_label(trend_score, adx_val, atr_pct, thr)

    # --- signals по блокам 1-3 ---
    signals: list[str] = []
    if all(p > 0 for p in ema_parts):
        signals.append("EMA bull stack")
    elif all(p < 0 for p in ema_parts):
        signals.append("EMA bear stack")
    elif ema_stack_score != 0:
        signals.append("EMA mixed")
    if _finite(ema50_slope_pct) and ema50_slope_pct > 0:
        signals.append("EMA50 rising")
    elif _finite(ema50_slope_pct) and ema50_slope_pct < 0:
        signals.append("EMA50 falling")
    if structure["label"] in ("HH/HL", "LH/LL"):
        signals.append(f"{structure['label']} structure")
    elif structure["label"] == "mixed":
        signals.append("mixed structure")
    if vwap_score > 0:
        signals.append("price above VWAP")
    elif vwap_score < 0:
        signals.append("price below VWAP")
    else:
        signals.append("price near VWAP")

    if _finite(adx_val):
        if adx_val < adx_flat:
            signals.append("ADX<20 flat")
        elif adx_val < float(thr.get("adx_forming", 25.0)):
            signals.append("ADX 20-25 forming")
        else:
            signals.append("ADX>25")
        if adx_val > float(thr.get("adx_overheated", 50.0)):
            signals.append("ADX>50 overheated")
        adx_prev = safe_prev(adx_series, 1)
        if _finite(adx_prev):
            signals.append("ADX rising" if adx_val > adx_prev else "ADX falling" if adx_val < adx_prev else "ADX flat")
    if _finite(atr_pct) and atr_pct < float(thr.get("atr_noise_min_pct", 0.08)):
        signals.append("ATR noise")
    if _finite(plus_di) and _finite(minus_di):
        signals.append("+DI>-DI" if plus_di > minus_di else "-DI>+DI" if minus_di > plus_di else "DI equal")

    # OI/CVD/volume signals (подробности — в reasons)
    oi_signal = oi_1["label"] if oi_1["label"] != "no data" else oi_4["label"]
    if oi_signal != "no data":
        signals.append(oi_signal)
    if _finite(cvd["ratio"]):
        signals.append("CVD positive" if cvd["ratio"] > 0 else "CVD negative" if cvd["ratio"] < 0 else "CVD flat")
    if taker_1["ratio"] is not None:
        signals.append("taker buy ratio >1" if taker_1["ratio"] > 1 else "taker buy ratio <1" if taker_1["ratio"] < 1 else "taker ratio 1")
    if _finite(vol_ratio):
        signals.append("volume above avg20" if vol_ratio >= vol_mult else "volume below avg20")

    trend_dir = 1 if plus_di > minus_di else -1 if minus_di > plus_di else 0
    symbol_data_for_rev = dict(symbol_data)
    symbol_data_for_rev.update(
        {
            "adx": adx_val,
            "adx_series": adx_series,
            "plus_di": plus_di,
            "minus_di": minus_di,
        }
    )
    reversal = _reversal_assessment(symbol_data_for_rev, cfg, trend_dir)
    for item in reversal["items"]:
        signals.append(item["signal"])
    # dedupe preserving order
    signals = list(dict.fromkeys(signals))

    if reversal["probability"] >= float(thr.get("watch_reversal_probability", 60.0)):
        recommendation = "WATCH_REVERSAL"
    elif trend in ("STRONG_UP", "WEAK_UP"):
        recommendation = "TREND_LONG"
    elif trend in ("STRONG_DOWN", "WEAK_DOWN"):
        recommendation = "TREND_SHORT"
    else:
        recommendation = "NO_TRADE"

    result = {
        "symbol": symbol,
        "time": _iso(now_ms),
        "trend": trend,
        "trend_score": trend_score,
        "trend_strength": round(trend_strength, 2),
        "reversal_probability": reversal["probability"],
        "reversal_direction": reversal["direction"],
        "preliminary": bool(preliminary),
        "signals": signals,
        "recommendation": recommendation,
    }
    funding_rate = _num((metrics.get("premium") or {}).get("lastFundingRate"))
    if not math.isfinite(funding_rate):
        hist_rates = [
            _num(x.get("fundingRate"))
            for x in (metrics.get("funding_history") or [])
            if isinstance(x, dict)
        ]
        hist_rates = [v for v in hist_rates if math.isfinite(v)]
        if hist_rates:
            funding_rate = hist_rates[-1]
    meta = {
        "price": _round(close, 8),
        "atr_pct": _round(atr_pct, 4),
        "adx": _round(adx_val, 3),
        "plus_di": _round(plus_di, 3),
        "minus_di": _round(minus_di, 3),
        "ema20": _round(ema20, 8),
        "ema50": _round(ema50, 8),
        "ema200": _round(ema200, 8),
        "ema50_slope_pct": _round(ema50_slope_pct, 4),
        "structure": structure["label"],
        "vwap": _round(vwap, 8),
        "vwap_diff_pct": _round(vwap_diff_pct, 4),
        "cvd": _round(daily.get("cvd"), 6),
        "cvd_ratio_1h": _round(cvd["ratio"], 6),
        "price_change_pct_1h": oi_1["price_change_pct"],
        "oi_change_pct_1h": oi_1["oi_change_pct"],
        "oi_change_pct_4h": oi_4["oi_change_pct"],
        "taker_ratio_1h": taker_1["ratio"],
        "volume_ratio_4h": _round(vol_ratio, 4),
        "funding_rate": _round(funding_rate, 8),
    }
    reasons = {
        "trend_breakdown": {
            "weights": tw,
            "scores": {k: _round(v, 6) for k, v in components.items()},
            "points": points,
            "raw_trend_score": _round(trend_score_raw, 4),
            "trend_score": trend_score,
            "trend": trend,
            "trend_strength": round(trend_strength, 2),
            "ema_parts": ema_parts,
            "structure": {
                "label": structure["label"],
                "high_label": structure["high_label"],
                "low_label": structure["low_label"],
                "score": _round(structure["score"], 4),
            },
            "adx": {
                "value": _round(adx_val, 3),
                "plus_di": _round(plus_di, 3),
                "minus_di": _round(minus_di, 3),
                "score": _round(adx_score, 6),
            },
            "atr_pct": _round(atr_pct, 4),
            "vwap": _round(vwap, 8),
            "oi": {"1h": oi_1, "4h": oi_4, "combined_score": _round(oi_score, 6)},
            "cvd": {"cvd": cvd, "taker_1h": taker_1, "taker_4h": taker_4, "combined_score": _round(cvd_score, 6)},
            "volume": {
                "ratio": _round(vol_ratio, 4),
                "mult": vol_mult,
                "full_ratio": vol_full,
                "direction_hint": dir_hint,
                "score": _round(volume_score, 6),
            },
        },
        "reversal_breakdown": {
            "probability": reversal["probability"],
            "direction": reversal["direction"],
            "up_weight": reversal["up_weight"],
            "down_weight": reversal["down_weight"],
            "weights": cfg["weights"]["reversal"],
            "signals": reversal["items"],
        },
        "recommendation": recommendation,
        "preliminary": bool(preliminary),
    }
    return {"result": result, "meta": meta, "reasons": reasons}


def collect_symbol_data(
    closed: dict[str, list[Candle]],
    forming: dict[str, Optional[Candle]],
    metrics: dict[str, Any],
    cfg: dict[str, Any],
    include_forming_4h: bool,
) -> dict[str, Any]:
    c4 = list(closed.get("4h", []))
    forming_4h = forming.get("4h")
    if include_forming_4h and forming_4h is not None:
        if not c4 or forming_4h.open_time > c4[-1].open_time:
            c4 = c4 + [forming_4h]
        elif forming_4h.open_time == c4[-1].open_time:
            c4 = c4[:-1] + [forming_4h]
    c1h = list(closed.get("1h", []))
    c15 = list(closed.get("15m", []))
    forming_15 = forming.get("15m")
    daily = list(c15)
    if forming_15 is not None:
        if not daily or forming_15.open_time > daily[-1].open_time:
            daily.append(forming_15)
        elif forming_15.open_time == daily[-1].open_time:
            daily[-1] = forming_15
    return {
        "c4": c4,
        "closed_1h": c1h,
        "closed_15m": c15,
        "c15_daily": daily,
        "metrics": metrics,
    }


def analyze_symbol(
    symbol: str,
    now_ms: int,
    closed: dict[str, list[Candle]],
    forming: dict[str, Optional[Candle]],
    metrics: dict[str, Any],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Возвращает готовый JSON по символу (основной блок + early)."""
    min_bars = cfg["service"]["min_bars"]
    if len(closed.get("4h", [])) < int(min_bars.get("4h", 205)):
        raise ValueError(f"not enough 4h bars: {len(closed.get('4h', []))}")
    if len(closed.get("1h", [])) < int(min_bars.get("1h", 60)):
        raise ValueError(f"not enough 1h bars: {len(closed.get('1h', []))}")
    if len(closed.get("15m", [])) < int(min_bars.get("15m", 20)):
        raise ValueError(f"not enough 15m bars: {len(closed.get('15m', []))}")

    main_data = collect_symbol_data(closed, forming, metrics, cfg, include_forming_4h=False)
    main = _analyze_state(symbol, now_ms, main_data, cfg, preliminary=False)

    out: dict[str, Any] = dict(main["result"])
    out["meta"] = main["meta"]
    out["_reasons"] = main["reasons"]

    forming_4h = forming.get("4h")
    if forming_4h is not None:
        early_data = collect_symbol_data(closed, forming, metrics, cfg, include_forming_4h=True)
        early_state = _analyze_state(symbol, now_ms, early_data, cfg, preliminary=True)
        out["early"] = early_state["result"]
        out["_early_reasons"] = early_state["reasons"]
    else:
        out["early"] = None
    return out


def public_symbol_json(analysis: dict[str, Any]) -> dict[str, Any]:
    """Убирает служебные поля _reasons перед записью в снимок."""
    return {k: v for k, v in analysis.items() if not k.startswith("_")}
