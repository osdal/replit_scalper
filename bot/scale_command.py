"""Добавление/убавление объёма открытой позиции по команде из дашборда.

Зачем файловый протокол, а не отдельный скрипт: уровни (SL/TP/объём) живут
в памяти процесса бота. Внешний скрипт поменял бы state-файл, но бот продолжил
бы работать со старыми значениями и перезаписал бы файл на следующей свече.
Поэтому команду исполняет сам бот, а обмен идёт через общий том:

    data/scale_cmd/<SYMBOL>.json         — команда (пишет сервис services/scale)
    data/scale_cmd/<SYMBOL>.result.json  — ответ бота (id совпадает с командой)

Команда:
    {"id": "...", "symbol": "ADAUSDT", "action": "preview"|"execute"|
     "reduce_preview"|"reduce_execute",
     "add_usdt": 50.0, "reduce_usdt": 30.0, "ts": 1234567890}

Действия:
  * preview / execute      — ДОБАВИТЬ объём (add_usdt, нотионал докупки);
  * reduce_preview / reduce_execute — УБАВИТЬ объём (reduce_usdt, нотионал
    части позиции для закрытия рыночным ордером).

Правила пересчёта (см. README §26):
  * объём: add_usdt / reduce_usdt — это НОТИОНАЛ (размер позиции в USDT), не маржа;
  * средний вход при добавке: (qty*entry + add_qty*fill) / (qty + add_qty) — считает биржа;
  * при убавлении средний вход не меняется (закрывается часть позиции по текущей цене);
  * TP: reverse-цикл — безубыток + reverse_profit_pct (та же формула, что в
    main._reverse_cycle_tp_price); обычная позиция — entry ± tp1_pct;
  * SL: сохраняем ТЕКУЩИЙ риск в долларах (qty_old*|sl-entry|), поэтому при
    большем объёме стоп встаёт БЛИЖЕ к цене, при меньшем — ДАЛЬШЕ;
  * биржевой backstop ставится за виртуальным SL на exchange_sl_backstop_pct.
"""

import asyncio
import json
import os
import time
import uuid
from typing import Optional

_this = os.path.dirname(os.path.abspath(__file__))
BOT_ENV = (os.getenv("BOT_ENV") or "testnet").strip().lower() or "testnet"
CMD_DIR = os.getenv("SCALE_CMD_DIR") or os.path.join(_this, "..", "data", "scale_cmd")
MAX_ADD_USDT = float(os.getenv("SCALE_MAX_ADD_USDT") or "1000")
# Команда старше этого возраста НЕ исполняется: файл мог остаться с прошлого
# запроса, пока бот не работал. Иначе при старте бот выполнил бы чужую давнюю
# операцию. Сервис дополнительно удаляет свой файл по таймауту.
CMD_MAX_AGE_SEC = float(os.getenv("SCALE_CMD_MAX_AGE_SEC") or "60")

_LOCK = asyncio.Lock()
_LAST_ID: dict = {}


def _cmd_path(symbol: str) -> str:
    return os.path.join(CMD_DIR, f"{symbol.upper()}.json")


def _result_path(symbol: str) -> str:
    return os.path.join(CMD_DIR, f"{symbol.upper()}.result.json")


def _atomic_write(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, allow_nan=False)
    os.replace(tmp, path)


def _round(v, n: int = 8):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x or x in (float("inf"), float("-inf")):
        return None
    return round(x, n)


def _read_cap_pct() -> float:
    """Глобальный лимит убытка позиции (%), если cum_cap.pct ещё не посчитан."""
    path = os.path.join(_this, "..", "data", f"global_limits_{BOT_ENV}.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return float(data.get("max_position_loss_pct") or 0.0)
    except Exception:
        return 0.0


async def _mark_price(order_mgr, symbol: str) -> float:
    try:
        mp = await order_mgr.client.futures_mark_price(symbol=symbol)
        px = float((mp or {}).get("markPrice") or 0.0)
        if px > 0:
            return px
    except Exception:
        pass
    ticker = await order_mgr.client.futures_symbol_ticker(symbol=symbol)
    return float((ticker or {}).get("price") or 0.0)


async def _live_backstop_trigger(order_mgr, symbol: str, direction: str) -> Optional[float]:
    """Текущий триггер живого closePosition-стопа (для наглядности в preview)."""
    close_side = "SELL" if direction == "LONG" else "BUY"
    try:
        algo = await order_mgr.client.futures_get_open_algo_orders(symbol=symbol)
    except Exception:
        return None
    for a in algo or []:
        if ((a.get("side") or "").upper() != close_side):
            continue
        if not (a.get("closePosition") or str(a.get("closePosition")).lower() == "true"):
            continue
        try:
            trig = float(a.get("triggerPrice") or 0.0)
        except (TypeError, ValueError):
            continue
        if trig > 0:
            return trig
    return None


def _compute_targets(
    direction: str,
    qty: float,
    entry: float,
    mark: float,
    qty_old: float,
    entry_old: float,
    sl_old: float,
    cfg,
    net_realized: float,
    is_reverse: bool,
    tick: float = 0.0,
    bs_pct: float = 2.0,
) -> dict:
    """Новые TP/SL под фактический объём. Чистая функция (удобно тестировать)."""
    tick = float(tick or 0.0)

    # --- SL: тот же риск в USD, поэтому ближе к цене при большем объёме ---
    if sl_old <= 0:
        sl_pct = float(getattr(cfg, "sl_pct", 1.0) or 1.0) / 100.0
        sl_old = entry_old * (1 - sl_pct) if direction == "LONG" else entry_old * (1 + sl_pct)
    risk_usd = abs(float(qty_old) * (float(sl_old) - float(entry_old)))
    if risk_usd <= 0:
        risk_usd = abs(float(qty_old) * float(entry_old)
                       * float(getattr(cfg, "sl_pct", 1.0) or 1.0) / 100.0)

    if direction == "LONG":
        new_sl = entry - risk_usd / qty
    else:
        new_sl = entry + risk_usd / qty

    # Стоп обязан быть на убыточной стороне от входа и не вплотную к цене,
    # иначе он сработает сразу после операции.
    min_dist = max(tick * 3.0, mark * 0.001)
    if direction == "LONG":
        if tick > 0:
            new_sl = min(new_sl, entry - tick)
        new_sl = min(new_sl, mark - min_dist)
    else:
        if tick > 0:
            new_sl = max(new_sl, entry + tick)
        new_sl = max(new_sl, mark + min_dist)
    if new_sl <= 0:
        raise RuntimeError(f"SL получился <= 0 ({new_sl}) — добавка слишком велика")

    # --- TP ---
    if is_reverse:
        fee = float(getattr(cfg, "taker_fee_pct", 0.05) or 0.05)
        prof = float(getattr(cfg, "reverse_profit_pct", 0.1) or 0.1)
        s = 1.0 if direction == "LONG" else -1.0
        denom = qty * (s - fee / 100.0 - prof / 100.0)
        if abs(denom) < 1e-12:
            raise RuntimeError("не удалось посчитать TP (нулевой знаменатель)")
        new_tp = (s * qty * entry - float(net_realized)) / denom
    else:
        tp_pct = float(getattr(cfg, "tp1_pct", 1.0) or 1.0) / 100.0
        new_tp = entry * (1 + tp_pct) if direction == "LONG" else entry * (1 - tp_pct)

    # Геометрия TP: на прибыльной стороне от входа (иначе лимит уйдёт рынком).
    if direction == "LONG" and new_tp <= entry:
        new_tp = entry + max(tick, entry * 1e-4)
    if direction == "SHORT" and new_tp >= entry:
        new_tp = entry - max(tick, entry * 1e-4)

    # --- биржевой backstop: за виртуальным SL ---
    if direction == "LONG":
        new_bs = new_sl * (1 - bs_pct / 100.0)
    else:
        new_bs = new_sl * (1 + bs_pct / 100.0)

    # --- Убыток при достижении нового SL ---
    # По текущей ноге: PnL = (SL - entry) * qty * sign (без комиссии закрытия).
    # По позиции: реализованный PnL прошлых ног цикла + PnL текущей ноги.
    sign = 1.0 if direction == "LONG" else -1.0
    leg_pnl_at_sl = (new_sl - entry) * qty * sign
    position_pnl_at_sl = float(net_realized or 0.0) + leg_pnl_at_sl

    return {
        "new_sl": new_sl,
        "new_bs": new_bs,
        "new_tp": new_tp,
        "risk_usd": risk_usd,
        # Фактический риск при НОВОМ стопе (после возможного прижатия к цене):
        # именно его пользователь увидит в таблице, чтобы сравнивать с текущим.
        "actual_risk_usd": abs(qty * (new_sl - entry)),
        "leg_pnl_at_sl": leg_pnl_at_sl,
        "position_pnl_at_sl": position_pnl_at_sl,
        "bs_pct": bs_pct,
    }


def _tick_and_bs(order_mgr, cfg) -> tuple:
    """(tickSize, эффективный % backstop за виртуальным SL)."""
    try:
        tick = float(getattr(order_mgr, "_tick_size", 0) or 0)
    except (TypeError, ValueError):
        tick = 0.0
    raw = 2.0
    try:
        raw = float(getattr(cfg, "exchange_sl_backstop_pct", 2.0) or 0.0)
    except (TypeError, ValueError):
        pass
    try:
        bs_pct = float(order_mgr._effective_backstop_pct(raw))
    except Exception:
        bs_pct = raw
    return tick, bs_pct


def _pct_dist(price: float, ref: float) -> Optional[float]:
    if ref <= 0 or price <= 0:
        return None
    return round(abs(price - ref) / ref * 100.0, 3)


async def _snapshot(order_mgr, tracker, cfg, cum_cap) -> dict:
    pos = tracker.position
    if pos is None:
        raise RuntimeError("нет открытой позиции в трекере")
    # Свежий объём/вход с биржи: иначе TTL-кэш позиции может отдать устаревшие
    # qty/entry, и риск посчитается не от той базы.
    order_mgr._invalidate_position_cache()
    info = await order_mgr.get_position_info()
    if info is None:
        raise RuntimeError("позиция не найдена на бирже")
    qty = float(info["qty"])
    entry = float(info["entry_price"])
    direction = str(info["direction"])
    if direction != pos.direction:
        raise RuntimeError(
            f"направление на бирже {direction} != в трекере {pos.direction} — сверка не пройдена"
        )
    mark = await _mark_price(order_mgr, cfg.symbol)
    if mark <= 0:
        raise RuntimeError("не удалось получить цену (mark price)")

    upnl = float(info.get("unrealized_pnl") or 0.0)
    net_realized = 0.0
    try:
        nr, _, _ = await tracker.cycle_realized_net()
        if nr is not None:
            net_realized = float(nr)
    except Exception:
        net_realized = float(getattr(pos, "reversed_from_pnl", 0.0) or 0.0)

    try:
        wallet = float(await order_mgr.get_balance("live", force=True))
    except Exception:
        wallet = 0.0

    ref = 0.0
    try:
        ref = float((getattr(cum_cap, "_ref", {}) or {}).get(cfg.symbol) or 0.0)
    except Exception:
        ref = 0.0
    if ref <= 0:
        ref = wallet
    pct = float(getattr(cum_cap, "pct", 0) or 0.0) or _read_cap_pct()
    usd_cap = float(getattr(cum_cap, "usd_cap", 0) or 0.0)
    threshold = usd_cap if usd_cap > 0 else ref * pct / 100.0
    cycle_pnl = net_realized + upnl
    cap_left = threshold + cycle_pnl  # сколько USD убытка ещё влезает до лимита

    live_bs = await _live_backstop_trigger(order_mgr, cfg.symbol, direction)

    return {
        "pos": pos,
        "qty": qty,
        "entry": entry,
        "direction": direction,
        "mark": mark,
        "upnl": upnl,
        "net_realized": net_realized,
        "cycle_pnl": cycle_pnl,
        "wallet": wallet,
        "cap_pct": pct,
        "cap_usd": threshold,
        "cap_left_usd": cap_left,
        "live_backstop": live_bs,
    }


def _before_view(snap: dict) -> dict:
    pos = snap["pos"]
    mark = snap["mark"]
    sl = float(pos.sl_price or 0)
    tp = float(pos.tp1_price or pos.tp2_price or 0)
    risk = abs(snap["qty"] * (sl - snap["entry"])) if sl > 0 else None
    sign = 1.0 if snap["direction"] == "LONG" else -1.0
    leg_pnl_at_sl = (
        (sl - snap["entry"]) * snap["qty"] * sign if sl > 0 else None
    )
    position_pnl_at_sl = (
        snap["net_realized"] + leg_pnl_at_sl
        if leg_pnl_at_sl is not None else None
    )
    return {
        "direction": snap["direction"],
        "is_reverse": bool(getattr(pos, "is_reverse", False)),
        "chain_step": int(getattr(pos, "reverse_chain_step", 0) or 0),
        "qty": _round(snap["qty"], 8),
        "entry": _round(snap["entry"], 10),
        "mark": _round(mark, 10),
        "sl": _round(sl, 10),
        "sl_backstop": _round(snap.get("live_backstop") or 0, 10) or None,
        "tp": _round(tp, 10),
        "risk_usd": _round(risk, 4) if risk is not None else None,
        "leg_loss_usd": _round(leg_pnl_at_sl, 4) if leg_pnl_at_sl is not None else None,
        "position_loss_usd": (
            _round(position_pnl_at_sl, 4)
            if position_pnl_at_sl is not None else None
        ),
        "upnl": _round(snap["upnl"], 4),
        "cycle_pnl": _round(snap["cycle_pnl"], 4),
        "wallet": _round(snap["wallet"], 4),
        "cap_pct": _round(snap["cap_pct"], 2),
        "cap_usd": _round(snap["cap_usd"], 4),
        "cap_left_usd": _round(snap["cap_left_usd"], 4),
        "sl_dist_pct": _pct_dist(sl, mark) if sl > 0 else None,
        "tp_dist_pct": _pct_dist(tp, mark) if tp > 0 else None,
        "cap_dist_pct": _pct_dist(mark - snap["cap_left_usd"] / snap["qty"], mark)
        if snap["qty"] > 0 and snap["cap_left_usd"] > 0 else None,
        "notional_usd": _round(snap["qty"] * mark, 2),
    }


async def _build_plan(order_mgr, tracker, cfg, cum_cap, add_usdt: float = 0.0,
                      reduce_usdt: Optional[float] = None) -> dict:
    snap = await _snapshot(order_mgr, tracker, cfg, cum_cap)
    pos = snap["pos"]
    mark = snap["mark"]
    direction = snap["direction"]
    qty_old = snap["qty"]
    entry_old = snap["entry"]

    # ---------- УБАВЛЕНИЕ объёма ----------
    if reduce_usdt is not None and reduce_usdt > 0:
        return await _build_reduce_plan(order_mgr, snap, pos, mark, direction,
                                        qty_old, entry_old, cfg, reduce_usdt)

    # ---------- ДОБАВЛЕНИЕ объёма ----------
    if add_usdt <= 0:
        raise RuntimeError("сумма добавки должна быть > 0")
    if add_usdt > MAX_ADD_USDT:
        raise RuntimeError(f"сумма добавки больше лимита ${MAX_ADD_USDT:.0f}")

    raw_qty = add_usdt / mark
    add_qty = await order_mgr._adjust_qty(raw_qty, mode="live")
    min_notional = await order_mgr._get_min_notional_usd()
    if add_qty <= 0:
        raise RuntimeError(
            f"объём {raw_qty:.8f} округлился до 0 по шагу лота "
            f"(stepSize={getattr(order_mgr, '_step_size', '?')}) — добавьте сумму"
        )
    if add_qty * mark < min_notional:
        raise RuntimeError(
            f"нотионал ${add_qty * mark:.2f} меньше минимума ${min_notional:.2f}"
        )

    leverage = max(1.0, float(getattr(cfg, "leverage", 1) or 1))
    need_margin = add_qty * mark / leverage
    try:
        acct = await order_mgr.client.futures_account()
        avail = float((acct or {}).get("availableBalance") or 0.0)
    except Exception:
        avail = 0.0
    if avail > 0 and need_margin > avail * 0.98:
        raise RuntimeError(
            f"не хватает маржи: нужно ${need_margin:.2f}, свободно ${avail:.2f}"
        )

    new_qty = qty_old + add_qty
    new_entry = (qty_old * entry_old + add_qty * mark) / new_qty

    tick, bs_pct = _tick_and_bs(order_mgr, cfg)
    t = _compute_targets(
        direction, new_qty, new_entry, mark,
        qty_old, entry_old, float(pos.sl_price or 0),
        cfg, snap["net_realized"], bool(getattr(pos, "is_reverse", False)),
        tick=tick, bs_pct=bs_pct,
    )
    new_sl = await order_mgr._adjust_price(t["new_sl"], mode="live")
    new_bs = await order_mgr._adjust_price(t["new_bs"], mode="live")
    new_tp = await order_mgr._adjust_price(t["new_tp"], mode="live")
    if new_sl <= 0 or new_tp <= 0:
        raise RuntimeError("не удалось округлить новые SL/TP по tickSize")

    cap_left_new = snap["cap_usd"] + snap["cycle_pnl"]
    warnings = []
    if new_tp and _pct_dist(new_tp, mark) is not None and _pct_dist(new_tp, mark) > 60:
        warnings.append("TP дальше 60% от цены — цикл глубоко в минусе, усреднение может не помочь")
    sl_dist = _pct_dist(new_sl, mark)
    if sl_dist is not None and sl_dist < 0.3:
        warnings.append("новый SL ближе 0.3% к цене — сработает почти сразу после операции")
    if cap_left_new <= 0:
        warnings.append("лимит убытка 30% уже исчерпан — операция закроет цикл сразу")
    if new_qty * mark > 5000:
        warnings.append("нотионал после добавки больше $5000 — проверьте риск")

    plan = {
        "add_usdt": _round(add_usdt, 2),
        "add_qty": _round(add_qty, 8),
        "fill_price_est": _round(mark, 10),
        "margin_usd": _round(need_margin, 4),
        "new_qty": _round(new_qty, 8),
        "new_entry": _round(new_entry, 10),
        "new_sl": _round(new_sl, 10),
        "new_sl_backstop": _round(new_bs, 10),
        "new_tp": _round(new_tp, 10),
        "new_risk_usd": _round(t["actual_risk_usd"], 4),
        "new_leg_loss_usd": _round(t["leg_pnl_at_sl"], 4),
        "new_position_loss_usd": _round(t["position_pnl_at_sl"], 4),
        "new_sl_dist_pct": sl_dist,
        "new_tp_dist_pct": _pct_dist(new_tp, mark),
        "new_cap_dist_pct": _pct_dist(mark - cap_left_new / new_qty, mark)
        if new_qty > 0 and cap_left_new > 0 else None,
        "new_notional_usd": _round(new_qty * mark, 2),
    }
    return {"before": _before_view(snap), "plan": plan, "warnings": warnings}


async def _build_reduce_plan(order_mgr, snap: dict, pos, mark: float,
                             direction: str, qty_old: float, entry_old: float,
                             cfg, reduce_usdt: float) -> dict:
    """Пересчёт уровней при УБАВЛЕНИИ объёма.

    Закрывается часть позиции на reduce_usdt (нотионал). Оставшаяся часть
    сохраняет средний вход entry_old. SL пересчитывается так, чтобы сохранить
    тот же риск в долларах — при меньшем объёме стоп отходит ДАЛЬШЕ от цены.
    """
    if reduce_usdt > MAX_ADD_USDT:
        raise RuntimeError(f"сумма убавления больше лимита ${MAX_ADD_USDT:.0f}")

    sign = 1.0 if direction == "LONG" else -1.0
    raw_qty = reduce_usdt / mark
    reduce_qty = await order_mgr._adjust_qty(raw_qty, mode="live")
    min_notional = await order_mgr._get_min_notional_usd()
    if reduce_qty <= 0:
        raise RuntimeError(
            f"объём убавления {raw_qty:.8f} округлился до 0 по шагу лота — укажите большую сумму"
        )
    if reduce_qty >= qty_old:
        raise RuntimeError(
            f"убавление {reduce_qty} >= текущий объём {qty_old} — позицию нельзя закрыть целиком этим способом"
        )
    if min_notional and reduce_qty * mark < min_notional:
        raise RuntimeError(
            f"нотионал убавления ${reduce_qty * mark:.2f} меньше минимума ${min_notional:.2f}"
        )

    new_qty = qty_old - reduce_qty
    new_entry = entry_old  # средний вход оставшейся части не меняется

    # PnL закрытой части (реализуется мгновенно при рыночном закрытии)
    realized_pnl_part = (mark - entry_old) * reduce_qty * sign
    net_realized_new = float(snap.get("net_realized") or 0.0) + realized_pnl_part

    # SL: тот же риск в USD, при меньшем объёме стоп отходит дальше от цены
    sl_old = float(pos.sl_price or 0)
    if sl_old <= 0:
        sl_pct = float(getattr(cfg, "sl_pct", 1.0) or 1.0) / 100.0
        sl_old = entry_old * (1 - sl_pct) if direction == "LONG" else entry_old * (1 + sl_pct)
    risk_usd = abs(float(qty_old) * (float(sl_old) - float(entry_old)))
    if risk_usd <= 0:
        risk_usd = abs(float(qty_old) * float(entry_old)
                       * float(getattr(cfg, "sl_pct", 1.0) or 1.0) / 100.0)

    if direction == "LONG":
        new_sl = new_entry - risk_usd / new_qty
    else:
        new_sl = new_entry + risk_usd / new_qty

    tick, bs_pct = _tick_and_bs(order_mgr, cfg)
    min_dist = max(tick * 3.0, mark * 0.001)
    if direction == "LONG":
        if tick > 0:
            new_sl = min(new_sl, new_entry - tick)
        new_sl = min(new_sl, mark - min_dist)
    else:
        if tick > 0:
            new_sl = max(new_sl, new_entry + tick)
        new_sl = max(new_sl, mark + min_dist)
    if new_sl <= 0:
        raise RuntimeError(f"SL получился <= 0 ({new_sl}) — убавление слишком велико")

    # --- TP ---
    is_reverse = bool(getattr(pos, "is_reverse", False))
    if is_reverse:
        fee = float(getattr(cfg, "taker_fee_pct", 0.05) or 0.05)
        prof = float(getattr(cfg, "reverse_profit_pct", 0.1) or 0.1)
        s = 1.0 if direction == "LONG" else -1.0
        denom = new_qty * (s - fee / 100.0 - prof / 100.0)
        if abs(denom) < 1e-12:
            raise RuntimeError("не удалось посчитать TP (нулевой знаменатель)")
        new_tp = (s * new_qty * new_entry - net_realized_new) / denom
    else:
        tp_pct = float(getattr(cfg, "tp1_pct", 1.0) or 1.0) / 100.0
        new_tp = new_entry * (1 + tp_pct) if direction == "LONG" else new_entry * (1 - tp_pct)

    if direction == "LONG" and new_tp <= new_entry:
        new_tp = new_entry + max(tick, new_entry * 1e-4)
    if direction == "SHORT" and new_tp >= new_entry:
        new_tp = new_entry - max(tick, new_entry * 1e-4)

    # --- биржевой backstop ---
    if direction == "LONG":
        new_bs = new_sl * (1 - bs_pct / 100.0)
    else:
        new_bs = new_sl * (1 + bs_pct / 100.0)

    # --- Убыток при достижении нового SL ---
    leg_pnl_at_sl = (new_sl - new_entry) * new_qty * sign
    position_pnl_at_sl = net_realized_new + leg_pnl_at_sl

    new_sl = await order_mgr._adjust_price(new_sl, mode="live")
    new_bs = await order_mgr._adjust_price(new_bs, mode="live")
    new_tp = await order_mgr._adjust_price(new_tp, mode="live")
    if new_sl <= 0 or new_tp <= 0:
        raise RuntimeError("не удалось округлить новые SL/TP по tickSize")

    cap_left_new = float(snap.get("cap_usd") or 0.0) + float(snap.get("cycle_pnl") or 0.0)
    warnings = []
    sl_dist = _pct_dist(new_sl, mark)
    if sl_dist is not None and sl_dist < 0.3:
        warnings.append("новый SL ближе 0.3% к цене — сработает почти сразу после операции")
    if cap_left_new <= 0:
        warnings.append("лимит убытка уже исчерпан — операция закроет цикл сразу")
    if new_qty * mark > 5000:
        warnings.append("нотионал после убавления больше $5000 — проверьте риск")

    plan = {
        "reduce_usdt": _round(reduce_usdt, 2),
        "reduce_qty": _round(reduce_qty, 8),
        "fill_price_est": _round(mark, 10),
        "new_qty": _round(new_qty, 8),
        "new_entry": _round(new_entry, 10),
        "new_sl": _round(new_sl, 10),
        "new_sl_backstop": _round(new_bs, 10),
        "new_tp": _round(new_tp, 10),
        "new_risk_usd": _round(abs(new_qty * (new_sl - new_entry)), 4),
        "new_leg_loss_usd": _round(leg_pnl_at_sl, 4),
        "new_position_loss_usd": _round(position_pnl_at_sl, 4),
        "new_sl_dist_pct": sl_dist,
        "new_tp_dist_pct": _pct_dist(new_tp, mark),
        "new_cap_dist_pct": _pct_dist(mark - cap_left_new / new_qty, mark)
        if new_qty > 0 and cap_left_new > 0 else None,
        "new_notional_usd": _round(new_qty * mark, 2),
    }
    return {"before": _before_view(snap), "plan": plan, "warnings": warnings}


async def _cancel_tp_limit(order_mgr, direction: str) -> int:
    """Снимает только TP-лимит (reduceOnly LIMIT) и условный TP, НЕ трогая backstop.

    Биржевой стоп остаётся на месте, пока идёт добавка: closePosition-ордер
    закрывает всю позицию, включая новый объём, поэтому окно без защиты
    минимально.
    """
    close_side = "SELL" if direction == "LONG" else "BUY"
    cancelled = 0
    try:
        open_orders = await order_mgr.client.futures_get_open_orders(symbol=order_mgr.cfg.symbol)
    except Exception:
        open_orders = []
    for o in open_orders or []:
        if ((o.get("type") or "").upper() != "LIMIT"
                or (o.get("side") or "").upper() != close_side):
            continue
        if not (o.get("reduceOnly") or str(o.get("reduceOnly")).lower() == "true"):
            continue
        try:
            await order_mgr.client.futures_cancel_order(
                symbol=order_mgr.cfg.symbol, orderId=o.get("orderId")
            )
            cancelled += 1
        except Exception:
            pass
    try:
        algo = await order_mgr.client.futures_get_open_algo_orders(symbol=order_mgr.cfg.symbol)
    except Exception:
        algo = []
    for a in algo or []:
        if ((a.get("orderType") or "").upper() != "TAKE_PROFIT_MARKET"
                or (a.get("side") or "").upper() != close_side
                or not a.get("closePosition")):
            continue
        try:
            await order_mgr.client.futures_cancel_algo_order(
                symbol=order_mgr.cfg.symbol, algoId=a.get("algoId")
            )
            cancelled += 1
        except Exception:
            pass
    return cancelled


async def _wait_position(order_mgr, direction: str, min_qty: float, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        order_mgr._invalidate_position_cache()
        info = await order_mgr.get_position_info()
        if info and str(info["direction"]) == direction and float(info["qty"]) >= min_qty:
            return info
        await asyncio.sleep(0.7)
    raise RuntimeError("биржа не подтвердила увеличение позиции за 12с")


async def _execute(order_mgr, tracker, cfg, cum_cap, log, add_usdt: float = 0.0,
                   reduce_usdt: Optional[float] = None) -> dict:
    if reduce_usdt is not None and reduce_usdt > 0:
        return await _execute_reduce(order_mgr, tracker, cfg, cum_cap, log, reduce_usdt)

    built = await _build_plan(order_mgr, tracker, cfg, cum_cap, add_usdt)
    plan = built["plan"]
    before = built["before"]
    pos = tracker.position
    direction = before["direction"]
    qty_old = float(before["qty"])

    if not tracker.has_open_position():
        raise RuntimeError("позиция закрылась до исполнения — команда отменена")

    cancelled = await _cancel_tp_limit(order_mgr, direction)
    log.warning(
        f"[SCALE] add volume start | {cfg.symbol} {direction} "
        f"add_usdt={add_usdt} add_qty={plan['add_qty']} cancelled_tp={cancelled}"
    )

    # Пока снимали TP, позицию могли закрыть (TP/SL/вручную). MARKET-ордер без
    # reduceOnly в этом случае открыл бы НОВУЮ позицию — поэтому сверяемся.
    order_mgr._invalidate_position_cache()
    info_now = await order_mgr.get_position_info()
    if (info_now is None
            or str(info_now.get("direction")) != direction
            or abs(float(info_now.get("qty") or 0) - qty_old) > max(1e-9, qty_old * 1e-4)):
        try:
            await order_mgr._place_tp_limit(direction, float(before.get("tp") or 0), qty_old)
        except Exception:
            pass
        raise RuntimeError("позиция изменилась перед добавкой — команда отменена")

    side = "BUY" if direction == "LONG" else "SELL"
    filled, vwap, chunks = await order_mgr._place_market_split(
        side, float(plan["add_qty"]), "live", fallback_price=float(before.get("mark") or 0)
    )
    if filled <= 0:
        # Возвращаем TP, чтобы позиция не осталась без цели.
        try:
            await order_mgr._place_tp_limit(direction, float(before["tp"]), qty_old)
        except Exception:
            pass
        raise RuntimeError("market-ордер не исполнился")

    try:
        info = await _wait_position(order_mgr, direction, qty_old + filled * 0.9)
        new_qty = float(info["qty"])
        new_entry = float(info["entry_price"])
    except Exception as e:
        # Биржа не подтвердила объём за 12с. Старый TP уже снят — оставлять
        # позицию без цели нельзя. Считаем по оценке и всё равно ставим TP/SL.
        log.warning(f"[SCALE] position not confirmed, using estimate | {e}")
        new_qty = qty_old + float(filled)
        fill_px = float(vwap or before.get("mark") or 0) or float(before.get("entry") or 0)
        new_entry = (
            (qty_old * float(before.get("entry") or 0) + float(filled) * fill_px)
            / max(new_qty, 1e-12)
        )
    mark = await _mark_price(order_mgr, cfg.symbol)
    if mark <= 0:
        mark = float(before.get("mark") or before.get("entry") or 0)

    tick, bs_pct = _tick_and_bs(order_mgr, cfg)
    t = _compute_targets(
        direction, new_qty, new_entry, mark,
        qty_old, float(before.get("entry") or 0), float(before.get("sl") or 0),
        cfg, float(before.get("cycle_pnl") or 0) - float(before.get("upnl") or 0),
        bool(before.get("is_reverse")),
        tick=tick, bs_pct=bs_pct,
    )
    new_sl = await order_mgr._adjust_price(t["new_sl"], mode="live")
    new_tp = await order_mgr._adjust_price(t["new_tp"], mode="live")

    tp_ok = False
    try:
        await order_mgr._place_tp_limit(direction, new_tp, new_qty)
        tp_ok = True
    except Exception as e:
        log.error(f"[SCALE] TP place failed | tp={new_tp} qty={new_qty}: {e}")

    algo_id = None
    try:
        order_mgr.backstop_algo_id = getattr(pos, "backstop_algo_id", None)
        algo_id = await order_mgr._place_exchange_backstop(
            direction, new_sl, qty=new_qty
        )
    except Exception as e:
        log.error(f"[SCALE] backstop place failed | sl={new_sl}: {e}")

    # Состояние в памяти — источник истины для бота.
    pos.entry_price = new_entry
    if getattr(pos, "tp1_hit", False):
        pos.total_qty = max(float(pos.total_qty or 0.0), new_qty)
    else:
        pos.total_qty = new_qty
    pos.remaining_qty = new_qty
    pos.sl_price = new_sl
    pos.tp1_price = new_tp
    pos.tp2_price = new_tp
    pos.exchange_tp_price = new_tp
    if algo_id:
        pos.backstop_algo_id = algo_id
    tracker._save_state()

    # Строка в дашборде: новый объём и средний вход (без new_leg — это та же нога).
    try:
        if tracker._trade_id and getattr(tracker, "reporter", None):
            await tracker.reporter.patch_trade(
                tracker._trade_id, {"qty": new_qty, "entry_price": new_entry}
            )
    except Exception as e:
        log.warning(f"[SCALE] DB qty/entry update failed: {e}")

    try:
        await tracker.sync_unrealized_pnl()
    except Exception:
        pass

    log.warning(
        f"[SCALE] add volume done | {cfg.symbol} {direction} "
        f"qty {qty_old}->{new_qty} entry {before['entry']}->{new_entry} "
        f"tp {before['tp']}->{new_tp} sl {before['sl']}->{new_sl} "
        f"filled={filled} vwap={vwap} chunks={chunks} tp_ok={tp_ok} algo={algo_id}"
    )

    after = {
        "qty": _round(new_qty, 8),
        "entry": _round(new_entry, 10),
        "mark": _round(mark, 10),
        "sl": _round(new_sl, 10),
        "sl_backstop": _round(t["new_bs"], 10),
        "tp": _round(new_tp, 10),
        "risk_usd": _round(t["actual_risk_usd"], 4),
        "leg_loss_usd": _round(t["leg_pnl_at_sl"], 4),
        "position_loss_usd": _round(t["position_pnl_at_sl"], 4),
        "filled_qty": _round(filled, 8),
        "vwap": _round(vwap, 10),
        "chunks": chunks,
        "tp_placed": tp_ok,
        "backstop_algo_id": algo_id,
        "sl_dist_pct": _pct_dist(new_sl, mark),
        "tp_dist_pct": _pct_dist(new_tp, mark),
    }
    return {
        "before": before,
        "plan": plan,
        "after": after,
        "warnings": built["warnings"],
    }


async def _execute_reduce(order_mgr, tracker, cfg, cum_cap, log, reduce_usdt: float) -> dict:
    """Реальное убавление объёма: закрываем часть позиции рыночным ордером
    в сторону противоположную позиции (Binance сам уменьшит позицию, т.к. qty <= текущий объём)."""
    built = await _build_plan(order_mgr, tracker, cfg, cum_cap, 0.0,
                              reduce_usdt=reduce_usdt)
    plan = built["plan"]
    before = built["before"]
    pos = tracker.position
    direction = before["direction"]
    qty_old = float(before["qty"])

    if not tracker.has_open_position():
        raise RuntimeError("позиция закрылась до исполнения — команда отменена")

    cancelled = await _cancel_tp_limit(order_mgr, direction)
    log.warning(
        f"[SCALE] reduce volume start | {cfg.symbol} {direction} "
        f"reduce_usdt={reduce_usdt} reduce_qty={plan['reduce_qty']} cancelled_tp={cancelled}"
    )

    # Пока снимали TP, позицию могли закрыть — сверяемся.
    order_mgr._invalidate_position_cache()
    info_now = await order_mgr.get_position_info()
    if (info_now is None
            or str(info_now.get("direction")) != direction
            or abs(float(info_now.get("qty") or 0) - qty_old) > max(1e-9, qty_old * 1e-4)):
        try:
            await order_mgr._place_tp_limit(direction, float(before.get("tp") or 0), qty_old)
        except Exception:
            pass
        raise RuntimeError("позиция изменилась перед убавлением — команда отменена")

    # Сторона противоположная позиции: закрываем часть SHORT → BUY market, LONG → SELL market.
    # Binance при qty <= текущего объёма просто уменьшит позицию (без reduceOnly).
    side = "SELL" if direction == "LONG" else "BUY"
    reduce_qty = float(plan["reduce_qty"])
    filled, vwap, chunks = await order_mgr._place_market_split(
        side, reduce_qty, "live", fallback_price=float(before.get("mark") or 0)
    )
    if filled <= 0:
        try:
            await order_mgr._place_tp_limit(direction, float(before["tp"]), qty_old)
        except Exception:
            pass
        raise RuntimeError("market-ордер убавления не исполнился")

    new_qty = qty_old - filled
    # При частичном закрытии средний вход оставшейся части не меняется.
    new_entry = float(before.get("entry") or 0)

    # Подтверждаем уменьшение позиции на бирже.
    try:
        info = await _wait_position(order_mgr, direction, new_qty * 0.9)
        new_qty = float(info["qty"])
        new_entry = float(info.get("entry_price") or new_entry)
    except Exception as e:
        log.warning(f"[SCALE] reduce position not confirmed, using estimate | {e}")

    mark = await _mark_price(order_mgr, cfg.symbol)
    if mark <= 0:
        mark = float(before.get("mark") or before.get("entry") or 0)

    # net_realized после фиксации PnL закрытой части:
    net_realized_old = float(before.get("cycle_pnl") or 0.0) - float(before.get("upnl") or 0.0)
    sign = 1.0 if direction == "LONG" else -1.0
    realized_pnl_part = (mark - float(before.get("entry") or 0)) * filled * sign
    net_realized_new = net_realized_old + realized_pnl_part

    tick, bs_pct = _tick_and_bs(order_mgr, cfg)
    t = _compute_targets(
        direction, new_qty, new_entry, mark,
        qty_old, float(before.get("entry") or 0), float(before.get("sl") or 0),
        cfg, net_realized_new, bool(before.get("is_reverse")),
        tick=tick, bs_pct=bs_pct,
    )
    new_sl = await order_mgr._adjust_price(t["new_sl"], mode="live")
    new_tp = await order_mgr._adjust_price(t["new_tp"], mode="live")

    tp_ok = False
    try:
        await order_mgr._place_tp_limit(direction, new_tp, new_qty)
        tp_ok = True
    except Exception as e:
        log.error(f"[SCALE] reduce TP place failed | tp={new_tp} qty={new_qty}: {e}")

    algo_id = None
    try:
        order_mgr.backstop_algo_id = getattr(pos, "backstop_algo_id", None)
        algo_id = await order_mgr._place_exchange_backstop(
            direction, new_sl, qty=new_qty
        )
    except Exception as e:
        log.error(f"[SCALE] reduce backstop place failed | sl={new_sl}: {e}")

    # Состояние в памяти — источник истины для бота.
    pos.entry_price = new_entry
    pos.total_qty = new_qty
    pos.remaining_qty = new_qty
    pos.sl_price = new_sl
    pos.tp1_price = new_tp
    pos.tp2_price = new_tp
    pos.exchange_tp_price = new_tp
    if algo_id:
        pos.backstop_algo_id = algo_id
    tracker._save_state()

    try:
        if tracker._trade_id and getattr(tracker, "reporter", None):
            await tracker.reporter.patch_trade(
                tracker._trade_id, {"qty": new_qty, "entry_price": new_entry}
            )
    except Exception as e:
        log.warning(f"[SCALE] reduce DB qty/entry update failed: {e}")

    try:
        await tracker.sync_unrealized_pnl()
    except Exception:
        pass

    log.warning(
        f"[SCALE] reduce volume done | {cfg.symbol} {direction} "
        f"qty {qty_old}->{new_qty} entry {before['entry']}->{new_entry} "
        f"tp {before['tp']}->{new_tp} sl {before['sl']}->{new_sl} "
        f"filled={filled} vwap={vwap} chunks={chunks} tp_ok={tp_ok} algo={algo_id}"
    )

    after = {
        "qty": _round(new_qty, 8),
        "entry": _round(new_entry, 10),
        "mark": _round(mark, 10),
        "sl": _round(new_sl, 10),
        "sl_backstop": _round(t["new_bs"], 10),
        "tp": _round(new_tp, 10),
        "risk_usd": _round(abs(new_qty * (new_sl - new_entry)), 4),
        "leg_loss_usd": _round(t["leg_pnl_at_sl"], 4),
        "position_loss_usd": _round(t["position_pnl_at_sl"], 4),
        "filled_qty": _round(filled, 8),
        "vwap": _round(vwap, 10),
        "chunks": chunks,
        "tp_placed": tp_ok,
        "backstop_algo_id": algo_id,
        "sl_dist_pct": _pct_dist(new_sl, mark),
        "tp_dist_pct": _pct_dist(new_tp, mark),
    }
    return {
        "before": before,
        "plan": plan,
        "after": after,
        "warnings": built["warnings"],
    }


async def _process(cmd: dict, order_mgr, tracker, cfg, log, cum_cap) -> dict:
    action = str(cmd.get("action") or "").lower()
    base = {
        "id": cmd.get("id"),
        "symbol": cfg.symbol,
        "action": action,
        "ok": False,
        "error": None,
    }
    if action not in ("preview", "execute", "reduce_preview", "reduce_execute"):
        base["error"] = f"неизвестное действие: {action}"
        return base
    if str(cmd.get("symbol") or "").upper() != cfg.symbol.upper():
        base["error"] = "команда для другого символа"
        return base
    if not tracker.has_open_position():
        base["error"] = "нет открытой позиции"
        return base
    if (getattr(tracker.position, "mode", None) or cfg.mode) != "live":
        base["error"] = "бот не в live-режиме"
        return base
    try:
        add_usdt = float(cmd.get("add_usdt") or 0)
    except (TypeError, ValueError):
        add_usdt = 0.0
    try:
        reduce_usdt = float(cmd.get("reduce_usdt") or 0)
    except (TypeError, ValueError):
        reduce_usdt = 0.0

    async with _LOCK:
        try:
            if action == "preview":
                res = await _build_plan(order_mgr, tracker, cfg, cum_cap, add_usdt)
                base.update(res)
                base["ok"] = True
            elif action == "execute":
                res = await _execute(order_mgr, tracker, cfg, cum_cap, log, add_usdt)
                base.update(res)
                base["ok"] = True
            elif action == "reduce_preview":
                res = await _build_plan(order_mgr, tracker, cfg, cum_cap, 0.0,
                                        reduce_usdt=reduce_usdt)
                base.update(res)
                base["ok"] = True
            else:  # reduce_execute
                res = await _execute(order_mgr, tracker, cfg, cum_cap, log, 0.0,
                                     reduce_usdt=reduce_usdt)
                base.update(res)
                base["ok"] = True
        except Exception as e:
            log.error(f"[SCALE] command failed | action={action} add_usdt={add_usdt} "
                      f"reduce_usdt={reduce_usdt}: {e}")
            base["error"] = str(e)
    return base


async def _poll_once(order_mgr, tracker, cfg, log, cum_cap) -> None:
    path = _cmd_path(cfg.symbol)
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            cmd = json.load(f)
    except Exception:
        return  # файл ещё пишется — попробуем на следующем тике

    cmd_id = str(cmd.get("id") or "")
    if not cmd_id:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    try:
        cmd_ts = float(cmd.get("ts") or 0.0)
    except (TypeError, ValueError):
        cmd_ts = 0.0
    if cmd_ts > 0 and (time.time() - cmd_ts) > CMD_MAX_AGE_SEC:
        try:
            os.unlink(path)
        except OSError:
            pass
        log.warning(
            f"[SCALE] stale command dropped | id={cmd_id} "
            f"age={time.time() - cmd_ts:.0f}s > {CMD_MAX_AGE_SEC:.0f}s"
        )
        return
    if _LAST_ID.get(cfg.symbol) == cmd_id:
        return

    # Забираем файл сразу, чтобы не исполнить команду дважды.
    try:
        os.unlink(path)
    except OSError:
        pass

    log.info(
        f"[SCALE] command received | id={cmd_id} action={cmd.get('action')} "
        f"add_usdt={cmd.get('add_usdt')} reduce_usdt={cmd.get('reduce_usdt')}"
    )
    result = await _process(cmd, order_mgr, tracker, cfg, log, cum_cap)
    _LAST_ID[cfg.symbol] = cmd_id
    try:
        _atomic_write(_result_path(cfg.symbol), result)
    except Exception as e:
        log.error(f"[SCALE] could not write result file: {e}")


async def scale_command_loop(
    order_mgr, tracker, cfg, log, cum_cap, shutdown_event, interval: float = 1.0
) -> None:
    """Фоновая задача бота: раз в секунду проверяет команду из дашборда."""
    try:
        os.makedirs(CMD_DIR, exist_ok=True)
    except Exception:
        pass
    log.info(f"[SCALE] command loop started | dir={CMD_DIR}")
    while not shutdown_event.is_set():
        try:
            await _poll_once(order_mgr, tracker, cfg, log, cum_cap)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"[SCALE] poll error: {e}")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
