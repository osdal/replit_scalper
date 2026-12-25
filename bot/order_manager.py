import asyncio
import datetime
import json as _json
import logging
import math
import os
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Optional, Tuple

from binance import AsyncClient
from binance.exceptions import BinanceAPIException
from binance.enums import (
    SIDE_BUY, SIDE_SELL,
    ORDER_TYPE_MARKET, ORDER_TYPE_LIMIT,
    FUTURE_ORDER_TYPE_STOP_MARKET,
    TIME_IN_FORCE_GTC,
)

from config import (
    Config,
    chain_step_is_x2,
    reload_config_if_changed,
    reverse_w_pct_for_step,
    x2_max_atr_mult,
)
from rate_limit import is_ban_error, is_rate_limit_error, reset_ban_state, wait_for_ban
from strategy import Signal

# Аудит ордеров (только live): пишем в logs/<env>/orders_audit.jsonl.
BOT_ENV = (os.getenv("BOT_ENV") or "testnet").strip().lower() or "testnet"
_AUDIT_ENABLED = BOT_ENV == "live"
_AUDIT_PATH = os.path.join("logs", BOT_ENV, "orders_audit.jsonl")

# Бэкофф повторных попыток выставить TP-лимит после отказа биржи -2022.
# Тестнет иногда «резервирует» позицию фантомными bidNotional/askNotional:
# reduceOnly не принимается вообще, и бот повторял один и тот же отказ каждую
# свечу (12–16 раз в сутки на символ). Повтор с ТЕМИ ЖЕ ценой/объёмом в этом
# окне пропускается; смена параметров (переворот, пересчёт TP) сбрасывает его.
TP_REJECT_COOLDOWN_SEC = 1800.0


def _live_default_margin() -> float:
    """Глобальный дефолт маржи для live (USD, env LIVE_DEFAULT_MARGIN_USD)."""
    if BOT_ENV != "live":
        return 0.0
    try:
        return float(os.getenv("LIVE_DEFAULT_MARGIN_USD", "0") or 0)
    except (TypeError, ValueError):
        return 0.0


def _audit(event: str, **fields) -> None:
    """Пишет аудит-строку по ордеру (no-op вне live). Никогда не бросает."""
    if not _AUDIT_ENABLED:
        return
    try:
        rec = {"ts": datetime.datetime.utcnow().isoformat() + "Z", "env": BOT_ENV, "event": event}
        rec.update(fields)
        os.makedirs(os.path.dirname(_AUDIT_PATH), exist_ok=True)
        with open(_AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass

async def _exchange_position_qty(order_mgr) -> float:
    """Подписанное количество на бирже; 0 если позиции нет или запрос упал."""
    try:
        return float(await order_mgr._get_real_position_qty() or 0)
    except Exception:
        return 0.0


# TTL кэшей для дорогих read-only вызовов. Баланс — короткий, но достаточный,
# чтобы не дёргать REST несколько раз в одном цикле; инвалидируется после
# любой торговой операции. Позиции — /fapi/v3/positionRisk, самый тяжёлый по
# весу эндпоинт (~90% бюджета IP): 20с вместо 5с режет его вызовы вчетверо,
# не мешая SL/TP-тику (он идёт по WS/last-цене) и инвалидации после сделок.
BALANCE_CACHE_TTL_SEC = 10.0
# TTL кэша позиций можно поднять через env (testnet: 30с). Инвалидация после
# сделок и `fresh=True` в защитных проверках сохраняются.
POSITION_CACHE_TTL_SEC = float(os.getenv("POSITION_CACHE_TTL_SEC", "20"))


def _env_flag(name: str, default: str = "true") -> bool:
    return (os.getenv(name) or default).strip().lower() not in (
        "0", "false", "no", "off",
    )


# TTL кэша ATR для волатильностного гейта x2. Гейт вызывается на каждой
# попытке открыть ногу, а отказы (маржа/биржа) идут сериями по несколько в
# минуту — свечи за это время не меняются, отдельный REST-вызов на попытку
# не нужен.
X2_ATR_CACHE_SEC = 60.0


# Пред-проверка свободной маржи перед market-ордером reverse-ноги (ZEC #67693:
# 17 отказов -2019 за 58с, нога так и не открылась). Если свободной маржи в
# availableBalance не хватает на расчётный объём ноги — ордер не отправляем,
# а caller закрывает цикл по рынку (last_reverse_skip_reason="margin").
REVERSE_MARGIN_PRECHECK = _env_flag("REVERSE_MARGIN_PRECHECK", "true")
# Запас сверх расчётной маржи (комиссии/проскальзывание/округление вверх).
try:
    REVERSE_MARGIN_PRECHECK_BUFFER_PCT = float(
        os.getenv("REVERSE_MARGIN_PRECHECK_BUFFER_PCT", "3") or "3"
    )
except (TypeError, ValueError):
    REVERSE_MARGIN_PRECHECK_BUFFER_PCT = 3.0


def _direction_to_side(direction: str) -> str:
    return SIDE_BUY if direction == "LONG" else SIDE_SELL


def _position_upnl(p: dict) -> float:
    """Unrealized PnL позиции (USDT).

    Binance /fapi/v3/positionRisk отдаёт ключ `unRealizedProfit` (заглавная R);
    исторический `unrealizedProfit` принимаем для совместимости. Раньше читался
    только lowercase-ключ, из-за чего плавающий PnL всегда был 0 — cum-loss cap
    и EXPIRED не видели текущий результат цикла.
    """
    try:
        value = p.get("unRealizedProfit")
        if value is None:
            value = p.get("unrealizedProfit", 0)
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _opposite_side(direction: str) -> str:
    return SIDE_SELL if direction == "LONG" else SIDE_BUY


def calc_quantity(
    balance: float,
    risk_pct: float,
    sl_pct: float,
    entry_price: float,
    leverage: int = 1,
) -> float:
    """Рассчитывает размер позиции по формуле риска. leverage не влияет на qty (только на маржу)."""
    risk_amount = balance * risk_pct / 100
    sl_distance_pct = sl_pct / 100
    quantity = risk_amount / (entry_price * sl_distance_pct)
    return quantity


def _round_step(value: float, step: float) -> float:
    """Округление quantity ВНИЗ до шага биржи без ошибок двоичной точки.

    Старая реализация считала ``math.floor(value / step) * step``. Для
    value=73.1, step=0.1 деление даёт 730.9999999999999 → floor 730 → 73.0,
    то есть на один шаг МЕНЬШЕ позиции. Такой недобор закрывал 73.0 из 73.1 и
    оставлял на бирже остаток 0.1 — «пыль», которую нельзя ни защитить TP
    (биржа отвечает -2022 ReduceOnly), ни закрыть (-4164 notional). Поэтому
    считаем через Decimal: 73.1 / 0.1 = 731 ровно.
    """
    if value is None or step is None or step <= 0:
        return value
    d_step = Decimal(str(step))
    if d_step <= 0:
        return value
    steps = (Decimal(str(value)) / d_step).to_integral_value(rounding=ROUND_FLOOR)
    return float(steps * d_step)


def _round_step_up(value: float, step: float) -> float:
    """Округление quantity ВВЕРХ до шага биржи.

    Нужно только для флора MIN_NOTIONAL: объём ноги нельзя занизить, иначе
    позицию не защитить TP (биржа отвечает -2022) и не закрыть (-4164).
    """
    if value is None or step is None or step <= 0:
        return value
    d_step = Decimal(str(step))
    if d_step <= 0:
        return value
    steps = (Decimal(str(value)) / d_step).to_integral_value(rounding=ROUND_CEILING)
    return float(steps * d_step)


def _extract_max_leverage(data: object) -> Optional[int]:
    """Достаёт максимально допустимое плечо из ответа futures_leverage_bracket.

    python-binance возвращает ``[{"symbol": ..., "brackets": [...]}]``, но форма
    может отличаться (dict, список bracket-записей). Максимум — ``initialLeverage``
    самой низкой корзины (bracket 1 / минимальный notionalFloor). Парсим защитно
    и возвращаем None, если распознать не удалось.
    """
    blocks = []
    if isinstance(data, dict):
        blocks.append(data)
    elif isinstance(data, list):
        blocks.extend(item for item in data if isinstance(item, dict))

    for blk in blocks:
        brackets = blk.get("brackets")
        if brackets is None and ("initialLeverage" in blk or "leverage" in blk):
            # Ответ уже является одной bracket-записью.
            brackets = [blk]
        if not isinstance(brackets, list):
            continue
        best_key = None
        best_lev = None
        for b in brackets:
            if not isinstance(b, dict):
                continue
            raw_lev = b.get("initialLeverage", b.get("leverage"))
            try:
                lev = int(float(raw_lev))
            except (TypeError, ValueError):
                continue
            if lev < 1:
                continue
            try:
                bracket_no = int(b.get("bracket", 1))
            except (TypeError, ValueError):
                bracket_no = 1
            try:
                floor = float(b.get("notionalFloor", 0) or 0)
            except (TypeError, ValueError):
                floor = 0.0
            key = (bracket_no, floor)
            if best_key is None or key < best_key:
                best_key = key
                best_lev = lev
        if best_lev is not None:
            return best_lev
    return None


class OrderManager:
    def __init__(self, cfg: Config, logger: logging.Logger, client: Optional[AsyncClient] = None,
                 config_path: Optional[str] = None):
        self.cfg = cfg
        self.log = logger
        self.client = client
        # Путь к YAML: перед каждым входом перечитываем файл, чтобы правка
        # размера из дашборда применялась без рестарта процесса.
        self.config_path = config_path
        self._step_size: Optional[float] = None
        self._price_precision: Optional[int] = None
        self._tick_size: Optional[float] = None
        # Биржевые лимиты объёма: LOT_SIZE.maxQty и MARKET_LOT_SIZE.maxQty.
        self._max_qty: Optional[float] = None
        self._market_max_qty: Optional[float] = None
        # Биржевой минимум нотионала (MIN_NOTIONAL.notional), USD. 0 = нет/неизвестно.
        self._min_notional: Optional[float] = None
        # AlgoId живого биржевого backstop-стопа (STOP_MARKET, closePosition=true).
        # None = защиты на бирже нет. Персистится через Position.backstop_algo_id.
        self.backstop_algo_id: Optional[int] = None
        # Фактическая цена последнего выставленного биржевого TP-лимита
        # (0 = ордера нет / TP не выставлялся). Нужна реконсилятору, чтобы
        # отличить выход по TP от необъяснимого stale_close, если уровни
        # разошлись. Персистится через Position.exchange_tp_price.
        self.exchange_tp_price: float = 0.0
        # True, если TP стоит не reduceOnly-лимитом, а условным
        # TAKE_PROFIT_MARKET closePosition (fallback при -2022 от биржи).
        self.exchange_tp_conditional: bool = False
        # Причина, по которой реверс сознательно не открыт в прошлой попытке
        # ("dust" — хедж ниже MIN_NOTIONAL, "margin" — не хватило свободной
        # маржи, "rate_limit" — бан/лимит Binance). main.py не ретраит dust и
        # margin, а rate_limit откладывает решение до снятия бана.
        self.last_reverse_skip_reason: Optional[str] = None
        # Код/текст последней НЕУДАЧИ _place_exchange_backstop (None — успех или
        # штатный пропуск). main.py по нему закрывает ногу рынком, если биржа
        # отклонила возврат backstop (-2021 и т.п.) — без стопа ногу не оставляем.
        self.last_backstop_error: Optional[str] = None
        # Монотонное время последнего предупреждения о пылевом остатке
        # (лог не чаще раза в 30 минут — ордеров на пыль не ставим).
        self._dust_log_ts: float = 0.0
        # Read-only кэши дорогих вызовов (balance / position info).
        self._balance_cache = {"value": None, "free": None, "ts": 0.0, "mode": None}
        self._position_cache = {"value": None, "ts": 0.0, "symbol": None}
        # Кэш максимально допустимого плеча символа (bracket 1 initialLeverage).
        self._max_leverage_cache: Optional[int] = None
        # Кэш equity (с нереализованным PnL) для расчёта реф-депозита backstop.
        self._equity_cache = {"value": None, "ts": 0.0}
        # Кэш ATR(%) рабочего таймфрейма для волатильностного гейта x2.
        self._atr_cache = {"value": None, "ts": 0.0}
        # Последняя измеренная волатильность на x2-ноге (для лога [CHAIN_X2]).
        self._last_x2_atr_pct: Optional[float] = None
        self._last_x2_sl_atr_mult: Optional[float] = None
        # Последнее залогированное (configured, effective) для [LEVERAGE] clamped,
        # чтобы логировать зажим на старте и при каждом изменении, но не каждый вход.
        self._last_leverage_log: Optional[Tuple[int, int]] = None
        # Причина последнего отказа open_position (для ack ручной заявки).
        self.last_open_error: Optional[str] = None
        # orderId активного лимитного входа (пока ждём исполнения). Нужен
        # фоновой чистке stale-ордеров, чтобы не снять рабочий лимит, пока
        # позиция ещё не открыта.
        self.manual_limit_entry_id: Optional[int] = None

    # ------------------------------------------------------------------ #
    #  Read-only cache helpers                                             #
    # ------------------------------------------------------------------ #

    def _invalidate_balance_cache(self) -> None:
        self._balance_cache.update(value=None, free=None, ts=0.0, mode=None)

    def _invalidate_position_cache(self) -> None:
        self._position_cache.update(value=None, ts=0.0, symbol=None)

    def _invalidate_caches(self) -> None:
        """Сбрасывает оба кэша после торговой операции (entry/close/reverse)."""
        self._invalidate_balance_cache()
        self._invalidate_position_cache()

    # ------------------------------------------------------------------ #
    #  Symbol filters                                                      #
    # ------------------------------------------------------------------ #

    async def _get_symbol_filters(self) -> None:
        if self._step_size is not None:
            return
        info = await self.client.futures_exchange_info()
        for s in info["symbols"]:
            if s["symbol"] == self.cfg.symbol:
                self._price_precision = s.get("pricePrecision", 2)
                self._min_notional = 0.0
                for f in s["filters"]:
                    if f["filterType"] == "LOT_SIZE":
                        self._step_size = float(f["stepSize"])
                        self._max_qty = float(f["maxQty"])
                    if f["filterType"] == "MARKET_LOT_SIZE":
                        self._market_max_qty = float(f["maxQty"])
                    if f["filterType"] == "PRICE_FILTER":
                        self._tick_size = float(f["tickSize"])
                    if f["filterType"] == "MIN_NOTIONAL":
                        try:
                            self._min_notional = float(f.get("notional", 0) or 0)
                        except (TypeError, ValueError):
                            self._min_notional = 0.0
                return
        raise RuntimeError(f"Symbol {self.cfg.symbol} not found in futures_exchange_info")

    async def _get_min_notional_usd(self) -> float:
        """MIN_NOTIONAL символа в USD (0 = неизвестно/не задан)."""
        if self._min_notional is None:
            try:
                await self._get_symbol_filters()
            except Exception as e:
                self.log.debug(f"[LIVE] minNotional fetch failed: {e}")
        return float(self._min_notional or 0.0)

    async def _is_dust_notional(
        self, qty: float, price: float, factor: float = 0.98
    ) -> bool:
        """True, если notional позиции ниже биржевого MIN_NOTIONAL.

        Такую позицию биржа не даёт ни защитить, ни закрыть обычным ордером:
        reduceOnly отклоняется с -2022 («ReduceOnly Order is rejected»),
        обычный MARKET — с -4164 («notional must be no smaller than N»).
        Вызывающий код обязан пропустить TP/SL и убрать остаток через
        close_dust(). factor=0.98 — запас на округление цены.
        """
        try:
            qty = float(qty or 0.0)
            price = float(price or 0.0)
        except (TypeError, ValueError):
            return False
        if self.cfg.mode != "live" or qty <= 0 or price <= 0:
            return False
        min_notional = await self._get_min_notional_usd()
        if min_notional <= 0:
            return False
        return qty * price < min_notional * factor

    def _order_max_qty(self) -> Optional[float]:
        """Максимум qty на один ордер: MARKET_LOT_SIZE имеет приоритет над LOT_SIZE."""
        caps = [q for q in (self._market_max_qty, self._max_qty) if q and q > 0]
        return min(caps) if caps else None

    async def _adjust_qty(self, qty: float, mode: Optional[str] = None) -> float:
        if mode is None:
            mode = self.cfg.mode
        if mode != "live":
            return round(qty, 3)
        await self._get_symbol_filters()
        return _round_step(qty, self._step_size)

    async def _adjust_qty_up(self, qty: float, mode: Optional[str] = None) -> float:
        """Как _adjust_qty, но округляет вверх (флор MIN_NOTIONAL)."""
        if mode is None:
            mode = self.cfg.mode
        if mode != "live":
            return round(qty, 3)
        await self._get_symbol_filters()
        return _round_step_up(qty, self._step_size)

    async def _place_market_split(
        self, side: str, qty: float, mode: str, fallback_price: float = 0.0,
        round_up: bool = False,
    ) -> Tuple[float, float, int]:
        """Отправляет market-ордер(ы) суммарным объёмом qty, разбивая на части не
        больше биржевого maxQty (ограничение на ОДИН ордер). Каждая часть обязана
        пройти биржевой MIN_NOTIONAL, иначе ордер отклонят (-4164) — поэтому
        «хвост» меньше минимума либо подрезается в предыдущую часть, либо
        отбрасывается. Возвращает (filled_qty, vwap, chunks). Если весь объём
        отправить не удалось, filled_qty < qty (вызывающий считает это клампом).
        """
        await self._get_symbol_filters()
        max_qty = self._order_max_qty()
        price_ref = fallback_price if fallback_price and fallback_price > 0 else 0.0
        min_notional = await self._get_min_notional_usd()
        min_qty = (min_notional / price_ref) if (price_ref > 0 and min_notional > 0) else 0.0
        remaining = qty
        filled = 0.0
        notional = 0.0
        chunks = 0
        while remaining > 1e-12 and chunks < 50:
            if not max_qty or max_qty <= 0 or remaining <= max_qty:
                if min_qty > 0 and remaining < min_qty:
                    # остаток меньше MIN_NOTIONAL — отправить нельзя, отбрасываем
                    self.log.warning(
                        f"[REVERSE] split remainder below minNotional — dropping | "
                        f"remaining={remaining} min_qty={min_qty} price_ref={price_ref}"
                    )
                    break
                chunk = remaining
            else:
                chunk = max_qty
                # не оставляем «хвост» меньше MIN_NOTIONAL — подрезаем текущую часть
                if min_qty > 0 and (remaining - chunk) < min_qty:
                    chunk = remaining - min_qty
                if chunk <= 0 or chunk > max_qty:
                    chunk = max_qty
            if round_up and chunk >= remaining - 1e-12:
                # x2: последнюю часть округляем вверх, чтобы не потерять
                # stepSize и не сделать ногу меньше удвоенной.
                chunk = await self._adjust_qty_up(chunk, mode=mode)
            else:
                chunk = await self._adjust_qty(chunk, mode=mode)
            if chunk <= 0:
                break
            order = await self.client.futures_create_order(
                symbol=self.cfg.symbol, side=side, type=ORDER_TYPE_MARKET, quantity=chunk,
            )
            _audit("reverse_market_chunk", symbol=self.cfg.symbol, side=side,
                   qty=chunk, orderId=(order or {}).get("orderId"))
            fp = await self._get_fill_price(order, fallback_price)
            if fp and fp > 0:
                notional += chunk * fp
            filled += chunk
            chunks += 1
            remaining = round(remaining - chunk, 12)
        vwap = (notional / filled) if filled > 0 and notional > 0 else 0.0
        return filled, vwap, chunks

    async def _adjust_price(self, price: float, mode: Optional[str] = None) -> float:
        if mode is None:
            mode = self.cfg.mode
        if mode != "live":
            return round(price, 8)
        await self._get_symbol_filters()
        if self._tick_size:
            # Decimal, а не math.log10: для не-степенных тиков (0.005, 2.5)
            # старая формула брала неверное число знаков и портила цену.
            tick = Decimal(str(self._tick_size))
            steps = (Decimal(str(price)) / tick).to_integral_value(rounding=ROUND_HALF_UP)
            return float(steps * tick)
        return round(price, self._price_precision)

    # ------------------------------------------------------------------ #
    #  Position info                                                       #
    # ------------------------------------------------------------------ #

    async def _fetch_positions(self):
        """futures_position_information(cfg.symbol) с коротким TTL-кэшем.

        Никогда не бросает: при ошибке API возвращает последний кэш или None.
        При -1003 дожидается снятия бана (rate_limit) и отдаёт кэш/None, чтобы
        caller пропустил цикл, а не долбил REST во время бана.
        """
        now = time.monotonic()
        cache = self._position_cache
        if (cache["value"] is not None and cache["symbol"] == self.cfg.symbol
                and (now - cache["ts"]) < POSITION_CACHE_TTL_SEC):
            self.log.debug(f"[CACHE] position hit | {self.cfg.symbol}")
            return cache["value"]
        try:
            positions = await self.client.futures_position_information(symbol=self.cfg.symbol)
            reset_ban_state()
            cache.update(value=positions, ts=now, symbol=self.cfg.symbol)
            return positions
        except BinanceAPIException as e:
            if is_ban_error(e):
                await wait_for_ban(e, log=self.log)
            else:
                self.log.warning(
                    f"[LIVE] Could not fetch position info: {type(e).__name__}: {e!r}"
                )
        except Exception as e:
            self.log.warning(f"[LIVE] Could not fetch position info: {e}")
        if cache["value"] is not None and cache["symbol"] == self.cfg.symbol:
            self.log.warning(f"[CACHE] using cached position | {self.cfg.symbol}")
            return cache["value"]
        return None

    async def _get_real_position_qty(self, direction: str) -> float:
        positions = await self._fetch_positions()
        if positions is None:
            return -1.0
        for p in positions:
            amt = float(p.get("positionAmt", 0))
            if direction == "LONG" and amt > 0:
                return amt
            if direction == "SHORT" and amt < 0:
                return abs(amt)
        return 0.0

    async def _get_real_position_entry(self, direction: str) -> Optional[float]:
        positions = await self._fetch_positions()
        if positions is None:
            return None
        for p in positions:
            amt = float(p.get("positionAmt", 0))
            if (direction == "LONG" and amt > 0) or (direction == "SHORT" and amt < 0):
                return float(p.get("entryPrice", 0))
        return None

    async def get_unrealized_pnl(self, fresh: bool = False) -> Optional[float]:
        """Суммарный unrealized PnL по символу (USDT).

        В отличие от get_position_info различает «позиции нет» (0.0) и «не удалось
        получить данные» (None) — для защитных проверок это принципиально: сбой
        запроса нельзя трактовать как нулевой убыток.
        fresh=True — сначала сбросить TTL-кэш позиций.
        """
        if fresh:
            self._invalidate_position_cache()
        positions = await self._fetch_positions()
        if positions is None:
            return None
        total = 0.0
        for p in positions:
            try:
                if abs(float(p.get("positionAmt", 0) or 0)) > 0:
                    total += _position_upnl(p)
            except (TypeError, ValueError):
                continue
        return total

    async def get_position_info(self) -> dict | None:
        """
        Возвращает информацию о текущей позиции на Бинансе.
        Returns: {qty, entry_price, unrealized_pnl, direction} or None
        """
        positions = await self._fetch_positions()
        if positions is None:
            return None
        for p in positions:
            amt = float(p.get("positionAmt", 0))
            if abs(amt) > 0:
                return {
                    "qty": abs(amt),
                    "entry_price": float(p.get("entryPrice", 0)),
                    "unrealized_pnl": _position_upnl(p),
                    "direction": "LONG" if amt > 0 else "SHORT",
                }
        return None

    async def _get_fill_price(self, order: dict, fallback: float) -> float:
        avg = float(order.get("avgPrice", 0))
        if avg > 0:
            return avg

        fills = order.get("fills", [])
        if fills:
            total_qty = sum(float(f["qty"]) for f in fills)
            if total_qty > 0:
                return sum(float(f["price"]) * float(f["qty"]) for f in fills) / total_qty

        try:
            filled = await self.client.futures_get_order(
                symbol=self.cfg.symbol,
                orderId=order["orderId"],
            )
            avg = float(filled.get("avgPrice", 0))
            if avg > 0:
                return avg
        except Exception as e:
            self.log.warning(f"[LIVE] Could not fetch fill price: {e}")

        self.log.warning(f"[LIVE] Using signal price as fallback: {fallback}")
        return fallback

    async def get_balance(self, mode: Optional[str] = None, force: bool = False) -> float:
        """Баланс USDT. force=True — игнорировать TTL-кэш (нужно, когда баланс
        только что изменился из-за закрытия ноги)."""
        if mode is None:
            mode = self.cfg.mode
        if mode != "live":
            return self.cfg.paper_balance

        now = time.monotonic()
        cache = self._balance_cache
        if (not force and cache["value"] is not None and cache["mode"] == mode
                and (now - cache["ts"]) < BALANCE_CACHE_TTL_SEC):
            self.log.debug(f"[CACHE] balance hit | mode={mode}")
            return cache["value"]

        try:
            account = await self.client.futures_account_balance()
            for asset in account:
                if asset["asset"] == "USDT":
                    balance = float(asset["balance"])
                    try:
                        free = float(asset.get("availableBalance") or 0.0)
                    except (TypeError, ValueError):
                        free = 0.0
                    reset_ban_state()
                    cache.update(value=balance, free=free, ts=now, mode=mode)
                    return balance
            raise RuntimeError("USDT balance not found")
        except BinanceAPIException as e:
            if is_ban_error(e):
                await wait_for_ban(e, log=self.log)
            else:
                self.log.warning(f"[LIVE] balance fetch failed: {e}")
        except Exception as e:
            self.log.warning(f"[LIVE] balance fetch failed: {e}")

        # Никогда не роняем бота: отдаём последний известный баланс, иначе 0.0
        # (open_position в этом случае безопасно пропустит вход по qty <= 0).
        if cache["value"] is not None and cache["mode"] == mode:
            self.log.warning(f"[CACHE] using cached balance ${cache['value']:.2f}")
            return cache["value"]
        self.log.warning("[CACHE] no cached balance available, returning 0.0")
        return 0.0

    async def get_free_balance(self, mode: Optional[str] = None) -> float:
        """Свободная маржа (availableBalance) в USDT для live.

        Это депозит БЕЗ уже занятой под открытые позиции маржи: именно от него
        берётся position_size_pct. Для не-live возвращаем paper_balance.

        Использует тот же кэш, что и get_balance (availableBalance приходит в
        том же ответе futures_account_balance), поэтому лишнего REST-вызова в
        пределах одного цикла нет.
        """
        if mode is None:
            mode = self.cfg.mode
        if mode != "live":
            return self.cfg.paper_balance

        now = time.monotonic()
        cache = self._balance_cache
        if (cache.get("free") is not None and cache["mode"] == mode
                and (now - cache["ts"]) < BALANCE_CACHE_TTL_SEC):
            free = float(cache["free"])
        else:
            # Освежаем через get_balance: он заполняет и value, и free.
            await self.get_balance(mode)
            if cache.get("free") is not None and cache["mode"] == mode:
                free = float(cache["free"])
            else:
                free = 0.0

        # Testnet: availableBalance тестовой биржи (~$100) не отражает бумажный
        # депозит. Ограничиваем его paper_balance, иначе position_size_pct на
        # тестнете считается от $100 и вместо «$10-режима» даёт $40 нотионала.
        # Без этой поправки тестнёт не может проверить поведение live на $10.
        # Если же баланс не удался получить (бан/сеть) — фоллбекаем на paper_balance,
        # иначе free = 0 и бот не откроет позицию.
        if BOT_ENV == "testnet":
            try:
                paper = float(self.cfg.paper_balance or 0.0)
            except (TypeError, ValueError):
                paper = 0.0
            if paper > 0:
                if free > 0:
                    free = min(free, paper)
                else:
                    free = paper
        return free

    # ------------------------------------------------------------------ #
    #  Cancel helpers                                                      #
    # ------------------------------------------------------------------ #

    async def cancel_all_tp_sl(self, direction: str, mode: Optional[str] = None) -> None:
        if mode is None:
            mode = self.cfg.mode
        if mode != "live":
            return

        # Снимаем биржевой backstop первым: closePosition-ордер закрыл бы позицию
        # при срабатывании, если бы остался висеть после выхода/разворота.
        await self._cancel_exchange_backstop(self.backstop_algo_id)

        try:
            await self.client.futures_cancel_all_open_orders(symbol=self.cfg.symbol)
            self.log.info(f"[LIVE] Regular orders cancelled | symbol={self.cfg.symbol}")
        except Exception as e:
            self.log.warning(f"[LIVE] cancel regular orders error: {e}")

        try:
            algo_orders = await self.client.futures_get_open_algo_orders(symbol=self.cfg.symbol)
            for order in algo_orders:
                algo_id = order.get("algoId") or order.get("orderId")
                if algo_id:
                    try:
                        await self.client.futures_cancel_algo_order(
                            symbol=self.cfg.symbol,
                            algoId=algo_id
                        )
                        self.log.info(f"[LIVE] Algo order cancelled | algoId={algo_id}")
                    except Exception as ce:
                        self.log.warning(f"[LIVE] Could not cancel algo order {algo_id}: {ce}")
        except Exception as e:
            self.log.debug(f"[LIVE] cancel algo orders: {e}")

        await asyncio.sleep(1.0)

    # ------------------------------------------------------------------ #
    #  Place orders                                                        #
    # ------------------------------------------------------------------ #

    async def _place_sl(self, direction: str, sl_price: float, qty: float = 0.0) -> None:
        # SL-ордер на биржу НЕ выставляется: при достижении цены SL исходная
        # позиция не закрывается, а открывается обратная (см. open_reverse_position).
        # Уровень SL используется только как виртуальный триггер в трекере.
        self.log.info(f"[SL] Exchange stop-loss skipped (reverse strategy) | level={sl_price:.4f}")
        return

    # ------------------------------------------------------------------ #
    #  Exchange-side backstop stop (safety net, NOT the virtual SL)        #
    # ------------------------------------------------------------------ #
    #
    # Виртуальный SL остаётся виртуальным: при его достижении бот разворачивается
    # (см. open_reverse_position), а не закрывает позицию. Биржевой backstop — это
    # ШИРОКИЙ STOP_MARKET с closePosition=true, который нужен только если бот
    # офлайн/забанен и виртуальный SL некому обработать. Он всегда матчится с
    # размером позиции (closePosition=true), поэтому qty в ордер не передаётся.

    def _max_safe_backstop_pct(self) -> float:
        """Макс. дистанция биржевого backstop ЗА виртуальным SL (в %), ещё до ликвидации.

        При изолированной марже ликвидация наступает примерно на `100/leverage` %
        от входа минус maintenance margin. Виртуальный SL стоит на `sl_pct` от
        входа, поэтому запас «за SL» = `100/lev - mmr - sl_pct`. Берём 60% этого
        запаса: стоп обязан сработать ДО ликвидации даже при проскальзывании.

        При плече 75 и sl_pct=0.5: (1.333 - 0.5 - 0.5) * 0.6 ≈ 0.20% — старый
        фиксированный `exchange_sl_backstop_pct: 2` оказался бы за ликвидацией
        (≈0.83%) и не защитил бы вообще ничего.
        """
        try:
            lev = max(1, int(float(getattr(self.cfg, "leverage", 1) or 1)))
        except (TypeError, ValueError):
            lev = 1
        try:
            sl_pct = max(0.0, float(getattr(self.cfg, "sl_pct", 0.0) or 0.0))
        except (TypeError, ValueError):
            sl_pct = 0.0
        # Типичный maintenance margin для мелкого нотионала USDT-M.
        mmr_pct = 0.5
        room = (100.0 / lev) - mmr_pct - sl_pct
        if room <= 0:
            return 0.0
        return 0.6 * room

    def _effective_backstop_pct(self, configured: float) -> float:
        """Клампит заданный backstop до безопасного (до ликвидации) значения."""
        configured = float(configured or 0.0)
        cap = self._max_safe_backstop_pct()
        if cap <= 0:
            return 0.0
        if configured <= 0:
            return cap
        if configured > cap:
            self.log.info(
                f"[BACKSTOP] pct clamped {configured:.3f}% -> {cap:.3f}% "
                f"(leverage={getattr(self.cfg, 'leverage', '?')}, "
                f"sl_pct={getattr(self.cfg, 'sl_pct', '?')}) — иначе стоп за ликвидацией"
            )
            return cap
        return configured

    async def _place_exchange_backstop(
        self, direction: str, sl_price: float, qty: float = 0.0,
        exact_trigger: Optional[float] = None,
    ) -> Optional[int]:
        """Ставит широкий биржевой STOP_MARKET (closePosition=true) как safety-net.

        trigger = LONG: sl_price * (1 - pct/100), SHORT: sl_price * (1 + pct/100),
        где pct = cfg.exchange_sl_backstop_pct, округлённый по tickSize символа.
        Если задан exact_trigger > 0 — ставится ровно по нему (без ±pct).
        Возвращает algoId или None. Никогда не бросает исключение.
        """
        # Сбрасываем прошлую ошибку: None в конце = «стоп на бирже есть или
        # backstop штатно выключен», и caller не должен закрывать ногу рынком.
        self.last_backstop_error = None
        if not getattr(self.cfg, "exchange_sl_backstop_enabled", True):
            self.log.debug("[BACKSTOP] Exchange backstop disabled — skipping")
            return None
        if sl_price is None or sl_price <= 0:
            self.log.debug(f"[BACKSTOP] Skipped: invalid sl_price={sl_price}")
            return None
        if self.client is None or self.cfg.mode != "live":
            self.log.debug("[BACKSTOP] Not live/paper without exchange — skipping")
            return None
        try:
            # Защита от дубля clientAlgoId: снимаем ранее известный backstop,
            # если он почему-то ещё жив (entry/reverse обычно уже отменили его).
            if self.backstop_algo_id:
                await self._cancel_exchange_backstop(self.backstop_algo_id)
            pct = self._effective_backstop_pct(
                float(getattr(self.cfg, "exchange_sl_backstop_pct", 2.0) or 0.0)
            )
            if pct <= 0:
                self.log.error(
                    f"[BACKSTOP] no safe distance before liquidation "
                    f"(leverage={getattr(self.cfg, 'leverage', '?')}, "
                    f"sl_pct={getattr(self.cfg, 'sl_pct', '?')}) — skipping backstop"
                )
                return None
            use_exact = exact_trigger is not None and exact_trigger > 0
            if direction == "LONG":
                trigger_raw = float(exact_trigger) if use_exact else sl_price * (1 - pct / 100)
                side = SIDE_SELL
                key = "long"
            else:
                trigger_raw = float(exact_trigger) if use_exact else sl_price * (1 + pct / 100)
                side = SIDE_BUY
                key = "short"
            trigger_price = await self._adjust_price(trigger_raw, mode="live")
            if trigger_price <= 0:
                self.log.error(
                    f"[BACKSTOP] Computed trigger price <= 0 | raw={trigger_raw} — skipping"
                )
                return None

            client_algo_id = f"botsl_{self.cfg.symbol[:10]}_{key}"

            # Тип цены триггера: CONTRACT_PRICE (last) по умолчанию, чтобы
            # выброс mark price на тонкой паре не снимал позицию раньше
            # реальной цены. MARK_PRICE остаётся опцией через конфиг.
            working_type = str(
                getattr(self.cfg, "exchange_sl_backstop_working_type", "CONTRACT_PRICE")
                or "CONTRACT_PRICE"
            ).upper()
            if working_type not in ("MARK_PRICE", "CONTRACT_PRICE"):
                self.log.warning(
                    f"[BACKSTOP] Unknown working_type={working_type!r} — "
                    f"falling back to CONTRACT_PRICE"
                )
                working_type = "CONTRACT_PRICE"

            # Биржа держит только один closePosition-ордер на направление
            # (-4130). Убираем «осиротевший» стоп/условный TP, оставшийся от
            # прошлого запуска или ручной постановки, иначе свой стоп не встанет.
            await self._cancel_close_position_orders(side)

            async def _create_backstop():
                return await self.client.futures_create_algo_order(
                    algoType="CONDITIONAL",
                    symbol=self.cfg.symbol,
                    side=side,
                    type="STOP_MARKET",
                    triggerPrice=trigger_price,
                    closePosition="true",
                    workingType=working_type,
                    clientAlgoId=client_algo_id,
                )

            try:
                resp = await _create_backstop()
            except BinanceAPIException as e:
                if getattr(e, "code", None) != -4130:
                    raise
                # Биржа разрешает только один условный closePosition-ордер на
                # направление. Снимаем все такие ордера по стороне (стоп важнее
                # TP, а выход по TP отработает виртуальный триггер + рынок).
                removed = await self._cancel_close_position_orders(side)
                if not removed:
                    raise
                self.log.warning(
                    f"[BACKSTOP] -4130: closePosition orders cancelled to make room "
                    f"for the stop | {direction} trigger={trigger_price}"
                )
                resp = await _create_backstop()
            algo_id = None
            if resp:
                raw_id = resp.get("algoId")
                if raw_id is not None:
                    try:
                        algo_id = int(raw_id)
                    except (TypeError, ValueError):
                        algo_id = None
            if algo_id is None:
                self.last_backstop_error = "no_algo_id"
                self.log.error(f"[BACKSTOP] No algoId in response: {resp}")
                return None
            self.backstop_algo_id = algo_id
            self.log.info(
                f"[BACKSTOP] Exchange stop placed | {direction} side={side} "
                f"trigger={trigger_price} sl={sl_price} pct={pct}% exact={use_exact} "
                f"workingType={working_type} "
                f"qty={qty} clientAlgoId={client_algo_id} algoId={algo_id}"
            )
            return algo_id
        except Exception as e:
            code = getattr(e, "code", None)
            self.last_backstop_error = (
                str(code) if code is not None
                else f"{type(e).__name__}: {e}"
            )
            self.log.error(
                f"[BACKSTOP] Failed to place exchange stop | "
                f"code={self.last_backstop_error} direction={direction} "
                f"sl={sl_price}: {e}",
                exc_info=True,
            )
            return None

    async def _has_close_position_order(self, side: str) -> bool:
        """True, если по стороне уже висит любой closePosition-ордер (стоп/TP).

        Биржа (testnet) разрешает только один такой ордер на направление и
        отвечает -4130 на второй.
        """
        if self.client is None or self.cfg.mode != "live":
            return False
        try:
            algo_orders = await self.client.futures_get_open_algo_orders(
                symbol=self.cfg.symbol
            )
        except Exception as e:
            self.log.debug(f"[TP] algo orders read failed: {e}")
            return False
        for a in algo_orders or []:
            if ((a.get("side") or "").upper() == side
                    and a.get("closePosition")):
                return True
        return False

    async def _cancel_close_position_orders(self, side: str) -> int:
        """Снимает ВСЕ closePosition-ордера по стороне (стопы и условные TP).

        Биржа (testnet) держит только один такой ордер на направление и отвечает
        -4130 на второй. Перед установкой своего стопа надо убрать «осиротевший»
        стоп, оставшийся от прошлого запуска/ручной постановки: символ обслуживает
        один бот, чужих ордеров здесь нет.
        """
        if self.client is None or self.cfg.mode != "live":
            return 0
        try:
            algo_orders = await self.client.futures_get_open_algo_orders(
                symbol=self.cfg.symbol
            )
        except Exception as e:
            self.log.debug(f"[BACKSTOP] algo orders read failed: {e}")
            return 0
        cancelled = 0
        for a in algo_orders or []:
            if ((a.get("side") or "").upper() != side
                    or not a.get("closePosition")):
                continue
            try:
                await self.client.futures_cancel_algo_order(
                    symbol=self.cfg.symbol, algoId=a.get("algoId")
                )
                cancelled += 1
                self.log.info(
                    f"[BACKSTOP] stale closePosition order cancelled | "
                    f"algoId={a.get('algoId')} type={a.get('orderType')}"
                )
            except Exception as e:
                self.log.warning(
                    f"[BACKSTOP] could not cancel closePosition order "
                    f"{a.get('algoId')}: {e}"
                )
        if cancelled:
            self.exchange_tp_conditional = False
        return cancelled

    async def _cancel_exchange_backstop(self, algo_id: Optional[int]) -> None:
        """Снимает биржевой backstop best-effort. Никогда не бросает исключение.

        DELETE /fapi/v1/algoOrder?algoId=<id>: подписанные параметры идут в query
        string (force_params=True), а не в body — как в рабочем algoDelete
        (grid-orders.ts). Для POST же (см. _place_exchange_backstop) подпись идёт
        в form body, а НЕ в URL (иначе Binance отдаёт -1022).
        """
        if not algo_id:
            return
        if self.client is None or self.cfg.mode != "live":
            return
        try:
            await self.client._request_futures_api(
                "delete", "algoOrder", True,
                force_params=True, data={"algoId": int(algo_id)},
            )
            self.log.info(f"[BACKSTOP] Exchange stop cancelled | algoId={algo_id}")
        except Exception as e:
            self.log.warning(f"[BACKSTOP] Could not cancel exchange stop algoId={algo_id}: {e}")
        finally:
            if self.backstop_algo_id == algo_id:
                self.backstop_algo_id = None

    async def _place_tp_limit(self, direction: str, price: float, qty: float) -> None:
        side  = _opposite_side(direction)
        price = await self._adjust_price(price, mode="live")
        qty   = await self._adjust_qty(qty, mode="live")
        if qty <= 0:
            self.log.warning(f"[LIVE] TP limit qty={qty} <= 0, skipping")
            return
        # Бэкофф после -2022: тот же TP (цена+объём) повторно не долбим.
        reject_key = (side, round(price, 8), round(qty, 8))
        last_reject = getattr(self, "_tp_reject", None)
        if (last_reject and last_reject[0] == reject_key
                and (time.monotonic() - last_reject[1]) < TP_REJECT_COOLDOWN_SEC):
            self.log.debug(
                f"[LIVE] TP limit skipped (cooldown after -2022) | "
                f"{direction} qty={qty} price={price} — virtual TP closes by market"
            )
            return
        try:
            await self.client.futures_create_order(
                symbol=self.cfg.symbol,
                side=side,
                type=ORDER_TYPE_LIMIT,
                price=price,
                quantity=qty,
                timeInForce=TIME_IN_FORCE_GTC,
                reduceOnly=True,
            )
            self.exchange_tp_conditional = False
            self._tp_reject = None
        except BinanceAPIException as e:
            if getattr(e, "code", None) != -2022:
                raise
            # Запоминаем отказ, чтобы не повторять его каждую свечу (см. бэкофф выше).
            self._tp_reject = (reject_key, time.monotonic())
            # -2022 при ЖИВОЙ позиции — не «нет позиции», а рассинхрон состояния
            # биржи: testnet оставляет «фантомные» объёмы в bidNotional/
            # askNotional после отмены/переворота позиции, и ЛЮБОЙ reduceOnly
            # ордер отклоняется (27.10 AVAXUSDT: bidNotional=77.2 при нуле
            # открытых ордеров). Защита всё равно нужна: условный
            # closePosition-ордер биржа принимает и закрывает позицию рынком при
            # достижении цены TP (цена хуже лимита только на проскальзывание).
            self.log.warning(
                f"[LIVE] TP reduceOnly rejected (-2022) | {direction} qty={qty} "
                f"price={price} — placing TAKE_PROFIT_MARKET closePosition"
            )
            # closePosition закрывает ВСЮ позицию. Для частичного TP (TP1 < 100%)
            # объём был бы неверным, а обычный LIMIT без reduceOnly мог бы открыть
            # встречную позицию — в этих случаях оставляем только backstop.
            try:
                real_qty = await self._get_real_position_qty(direction)
            except Exception as e:
                self.log.debug(f"[LIVE] TP fallback position check failed: {e}")
                real_qty = -1.0
            tol = max(float(self._step_size or 0.0), qty * 1e-4)
            if 0 <= real_qty <= tol:
                self.log.warning(
                    f"[LIVE] TP closePosition skipped: no live {direction} position "
                    f"(qty={qty}) — will retry on next sync"
                )
                return
            if real_qty > 0 and qty + tol < real_qty:
                self.log.error(
                    f"[LIVE] TP closePosition skipped: partial TP qty={qty} "
                    f"< position={real_qty} would close the whole position"
                )
                return
            if await self._has_close_position_order(side):
                # Биржа держит только один closePosition-ордер на направление:
                # уже стоит стоп — он важнее, а TP отработает виртуальный
                # триггер + рыночное закрытие.
                self.log.warning(
                    f"[LIVE] TP closePosition skipped: a closePosition order "
                    f"already covers {side} — virtual TP will close by market"
                )
                return
            try:
                await self.client.futures_create_order(
                    symbol=self.cfg.symbol,
                    side=side,
                    type="TAKE_PROFIT_MARKET",
                    stopPrice=price,
                    closePosition="true",
                    workingType="MARK_PRICE",
                )
            except BinanceAPIException as e2:
                if getattr(e2, "code", None) == -2021:
                    # Цена уже достигнута: условный ордер отклонён как
                    # «сработал бы сразу». Ставить нечего — позиция на целевом
                    # уровне, выход закроет ближайший тик/рыночное закрытие.
                    self.log.warning(
                        f"[LIVE] TP closePosition would trigger immediately | "
                        f"{direction} price={price} — position is at TP level"
                    )
                    return
                raise
            self.exchange_tp_conditional = True
            self.exchange_tp_price = price
            self.log.info(
                f"[LIVE] TP conditional placed | side={side} trigger={price} "
                f"qty={qty} (closePosition=true)"
            )
            _audit("tp_conditional", symbol=self.cfg.symbol, side=side,
                   price=price, qty=qty)
            return
        # Запоминаем ФАКТИЧЕСКУЮ цену биржевого TP-ордера (после _adjust_price).
        # Она может отличаться от внутреннего TP1 трекера, и тогда реконсилятор
        # не смог бы опознать выход по TP: выход по этому уровню закрывался бы
        # как stale_close. Трекер кладёт это поле в состояние позиции.
        self.exchange_tp_price = price
        self.log.info(f"[LIVE] TP limit placed | side={side} price={price} qty={qty}")
        _audit("tp_limit", symbol=self.cfg.symbol, side=side, price=price, qty=qty)

    async def _place_all_orders(
        self,
        direction: str,
        total_qty: float,
        sl_price: float,
        tp1_price: float,
        tp2_price: float,
        tp1_close_pct_override: Optional[float] = None,
    ) -> None:
        tp1_close_pct = (
            float(tp1_close_pct_override)
            if tp1_close_pct_override is not None
            else self.cfg.tp1_close_pct
        )
        tp1_qty = await self._adjust_qty(total_qty * tp1_close_pct / 100, mode="live")
        tp2_qty = await self._adjust_qty(total_qty - tp1_qty, mode="live")
        self.log.info(f"[ORDER] Placing all orders | sl_qty={total_qty} tp1_qty={tp1_qty} tp2_qty={tp2_qty}")

        # Пыль (< MIN_NOTIONAL) защитить нельзя: биржа отклонит reduceOnly TP
        # с -2022. Не пытаемся — оставляем остаток как есть и выходим, иначе
        # каждая свеча и каждый рестарт повторяют одну и ту же ошибку.
        if await self._is_dust_notional(total_qty, tp1_price):
            min_notional = await self._get_min_notional_usd()
            self.log.warning(
                f"[ORDER] Dust position | qty={total_qty} "
                f"notional≈${total_qty * (tp1_price or 0):.4f} "
                f"< minNotional=${min_notional:.2f} — TP/SL impossible, leaving residual"
            )
            await self.close_dust(direction)
            return

        await self._place_sl(direction, sl_price, qty=total_qty)
        try:
            await self._place_tp_limit(direction, tp1_price, tp1_qty)
            if tp2_qty <= 0 or tp1_close_pct >= 100:
                # TP1 закрывает весь объём — TP2 не нужен, не спамим warning'ами.
                self.log.debug(
                    f"[ORDER] TP2 skipped | tp1_close_pct={tp1_close_pct} tp2_qty={tp2_qty}"
                )
            else:
                await self._place_tp_limit(direction, tp2_price, tp2_qty)
        except BinanceAPIException as e:
            # -2022 = reduceOnly отклонён (нет позиции, встречный reduceOnly,
            # notional ниже минимума). Это НЕ повод прерывать весь свечной
            # цикл: позиция остаётся под виртуальным SL и биржевым backstop.
            if e.code == -2022:
                self.log.warning(
                    f"[ORDER] TP rejected (-2022 ReduceOnly) | qty={total_qty} "
                    f"— position stays SL-only: {e.message}"
                )
            else:
                self.log.error(f"[ORDER] Failed to place TP orders: {e}", exc_info=True)
        except Exception as e:
            self.log.error(f"[ORDER] Failed to place TP orders: {e}", exc_info=True)

        # Широкий биржевой safety-net поверх виртуального SL (reverse-логика не
        # затрагивается: _place_sl остаётся no-op). Ставим последним, чтобы при
        # провале TP-ордеров не оставить висячий backstop без позиции в трекере.
        await self._place_exchange_backstop(direction, sl_price, qty=total_qty)

    def _reverse_fee_params(self) -> Tuple[float, float, float]:
        """(f_in, f_out, p) для unified reverse-сайзинга в ДОЛЯХ (не %).

        f_in  — комиссия входа новой ноги: ордер market → taker;
        f_out — комиссия выхода: КОНСЕРВАТИВНО taker, потому что плановый
                TP-лимит может не исполниться/истечь и позиция закроется
                рыночным (reduceOnly) ордером;
        p     — целевой профит сверх безубытка как доля от notional выхода.
        """
        taker = float(getattr(self.cfg, "taker_fee_pct", 0.05) or 0.0) / 100.0
        p = float(getattr(self.cfg, "reverse_profit_pct", 0.1) or 0.0) / 100.0
        return taker, taker, p

    async def cycle_loss_cap(
        self, *, new_dir: str, net_qty: float, entry: float,
        net_realized: float, virtual_sl: float, pct: float,
        ref_deposit: Optional[float] = None,
    ) -> Optional[dict]:
        """Прототип: цена, при которой убыток ЦИКЛА = pct% реф-депозита.

        Считает PnL всего цикла (реализованный net_realized + нереализованный
        новой нетто-ноги минус оценочные комиссии входа/выхода) и находит цену,
        где он равен -pct% от реф-депозита. Триггер клэмпится так, чтобы НИКОГДА
        не оказаться раньше виртуального SL (иначе биржевой стоп порвал бы реверс).

        Возвращает dict либо None:
          ref         — использованный реф-депозит (USD)
          p_cap       — «сырая» цена убытка pct% цикла
          trigger     — фактический триггер для STOP_MARKET (клэмпнутый)
          clamped     — True, если p_cap пришлось отодвинуть шире виртуального SL
          worst_pct   — фактический worst-case убыток (%) при trigger
          attainable  — достижим ли target pct% (worst_pct <= pct)
        """
        try:
            f_in, f_out, _p = self._reverse_fee_params()
            q = float(net_qty) if new_dir == "LONG" else -float(net_qty)
            if not entry or entry <= 0 or abs(q) <= 0:
                return None
            ref = float(ref_deposit) if (ref_deposit and ref_deposit > 0) else 0.0
            if ref <= 0:
                ref = await self._get_equity()
            if ref <= 0:
                try:
                    ref = await self.get_balance("live")
                except Exception:
                    ref = 0.0
            if ref <= 0:
                return None

            x = abs(float(pct)) / 100.0
            aq = abs(q)
            fee_in = f_in * aq * entry
            # cycle_pnl(P) = net_realized + q*(P-entry) - fee_in - f_out*aq*P
            denom = q - f_out * aq
            if abs(denom) < 1e-12:
                return None
            p_cap_raw = (-x * ref - float(net_realized) + q * entry + fee_in) / denom

            sl = float(virtual_sl) if (virtual_sl and virtual_sl > 0) else 0.0
            pct_bs = self._effective_backstop_pct(
                float(getattr(self.cfg, "exchange_sl_backstop_pct", 2.0) or 0.0)
            )
            if sl > 0 and new_dir == "LONG":
                gap = sl * (1 - pct_bs / 100.0)
                if p_cap_raw < sl:
                    trigger, clamped = max(p_cap_raw, gap), False
                else:
                    trigger, clamped = gap, True
            elif sl > 0:
                gap = sl * (1 + pct_bs / 100.0)
                if p_cap_raw > sl:
                    trigger, clamped = min(p_cap_raw, gap), False
                else:
                    trigger, clamped = gap, True
            else:
                trigger, clamped = p_cap_raw, False

            def _cycle_at(P: float) -> float:
                return float(net_realized) + q * (P - entry) - fee_in - f_out * aq * P

            worst = _cycle_at(trigger)
            worst_pct = (-worst) / ref * 100.0
            return {
                "ref": ref,
                "p_cap": p_cap_raw,
                "trigger": trigger,
                "clamped": clamped,
                "worst_pct": worst_pct,
                "attainable": worst_pct <= abs(float(pct)) + 1e-6,
            }
        except Exception as e:
            try:
                self.log.debug(f"[LOSSCAP] compute failed: {e}")
            except Exception:
                pass
            return None

    def _reverse_sizing(
        self, P: float, N: float, net_realized: float, U_eff: float, new_dir: str,
        w_pct: Optional[float] = None,
    ) -> Optional[Tuple[float, float, float, float, float, float, float]]:
        """Единый fee/profit-aware сайзинг реверса (1-й reverse и шаги цепочки).

        Подбирает совокупное знаковое нетто S_total (и новое плечо q = S_total - N)
        так, чтобы на T весь цикл давал профит p*|S_total|*T с учётом комиссий:

            w  = reverse_breakeven_pct/100 + reverse_fee_buffer_pct/100
            T  = P*(1+w)  (новое плечо LONG, N<0) | P*(1-w) (SHORT, N>0)
            f_in  = taker_fee_pct/100
            f_out = taker_fee_pct/100   (консервативно taker, см. _reverse_fee_params)
            p     = reverse_profit_pct/100
            |S_total| = [ -(net_realized + U_eff) + f_in*|N|*P ]
                        / [ |T-P| - f_in*P - (f_out+p)*T ]
            S_total = sign(new_leg) * |S_total|,  q = S_total - N

        U_eff = N*(P-A) считается вызывающим (A — entryPrice книги, fallback на
        биржевой unRealizedProfit). Возвращает (T, S_total, q, f_in, f_out, p, w)
        либо None, если знаменатель <= 0 или |S_total| <= 0: сайзинг невозможен,
        caller финализирует/принудительно закрывает как сегодня.
        """
        base_w = (
            float(w_pct) if w_pct is not None
            else float(getattr(self.cfg, "reverse_breakeven_pct", 0.5) or 0.0)
        )
        w = (
            base_w
            + float(getattr(self.cfg, "reverse_fee_buffer_pct", 0.0) or 0.0)
        ) / 100.0
        T = P * (1 + w) if new_dir == "LONG" else P * (1 - w)
        f_in, f_out, p = self._reverse_fee_params()
        denom = abs(T - P) - f_in * P - (f_out + p) * T
        if P <= 0 or denom <= 0:
            self.log.warning(
                f"[REVERSE] sizing aborted | denominator={denom} P={P} T={T} "
                f"N={N} net_realized={net_realized} U_eff={U_eff} "
                f"f_in={f_in} f_out={f_out} p={p} w={w} — no new leg"
            )
            return None
        s_abs = (-(net_realized + U_eff) + f_in * abs(N) * P) / denom
        if s_abs <= 0:
            self.log.warning(
                f"[REVERSE] sizing aborted | |S_total|={s_abs} denominator={denom} "
                f"P={P} T={T} N={N} net_realized={net_realized} U_eff={U_eff} "
                f"f_in={f_in} f_out={f_out} p={p} w={w} — no new leg"
            )
            return None
        S_total = s_abs if new_dir == "LONG" else -s_abs
        q = S_total - N
        return T, S_total, q, f_in, f_out, p, w

    # ------------------------------------------------------------------ #
    #  Волатильностный гейт x2 (см. config.x2_max_atr_mult)              #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _atr_pct_from_df(df, period: int = 14) -> Optional[float]:
        """ATR(%) последнего бара по свечам df (колонки high/low/close).

        Тот же ATR, что в strategy.calculate_indicators: TR = max(H-L, |H-C_prev|,
        |L-C_prev|), сглаживание Уайлдера. Возвращает ATR/last_close*100.
        """
        try:
            highs = [float(x) for x in df["high"].tolist()]
            lows = [float(x) for x in df["low"].tolist()]
            closes = [float(x) for x in df["close"].tolist()]
        except Exception:
            return None
        n = len(closes)
        period = max(int(period or 14), 1)
        if n < period + 1:
            return None
        trs = []
        for i in range(1, n):
            trs.append(max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            ))
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        last = closes[-1]
        if last <= 0 or atr <= 0:
            return None
        return atr / last * 100.0

    async def _atr_pct_now(self) -> Optional[float]:
        """ATR(%) рабочего таймфрейма символа с кэшем X2_ATR_CACHE_SEC.

        None — данные недоступны (нет клиента / ошибка REST). Никогда не бросает:
        гейт fail-closed, т.е. при None x2 не включается.
        """
        now = time.monotonic()
        cache = getattr(self, "_atr_cache", None)
        if cache is None:
            cache = self._atr_cache = {"value": None, "ts": 0.0}
        if cache["ts"] and (now - cache["ts"]) < X2_ATR_CACHE_SEC:
            return cache["value"]
        value: Optional[float] = None
        client = getattr(self, "client", None)
        if client is not None:
            interval = str(getattr(self.cfg, "timeframe", "5m") or "5m")
            period = int(getattr(self.cfg, "adx_period", 14) or 14)
            try:
                from market_data import get_recent_klines
                df = await get_recent_klines(
                    client, self.cfg.symbol, interval, limit=max(period * 4, 100)
                )
                value = self._atr_pct_from_df(df, period)
            except Exception as e:
                self.log.warning(
                    f"[CHAIN_X2] ATR fetch failed | {self.cfg.symbol} {interval}: {e}"
                )
                value = None
        cache["value"] = value
        cache["ts"] = now
        return value

    async def _x2_allowed_by_vol(self, step: int) -> bool:
        """Разрешена ли x2-нога по волатильности (SL >= mult x ATR).

        Fail-closed: если ATR неизвестен, x2 не включаем и нога считается
        обычной цепочкой. Решение и замер пишутся в лог.
        """
        mult_required = x2_max_atr_mult()
        if mult_required <= 0:
            return True
        atr_pct = await self._atr_pct_now()
        try:
            sl_pct = float(getattr(self.cfg, "sl_pct", 0.0) or 0.0)
        except (TypeError, ValueError):
            sl_pct = 0.0
        mult = (sl_pct / atr_pct) if (atr_pct and atr_pct > 0) else None
        self._last_x2_atr_pct = atr_pct
        self._last_x2_sl_atr_mult = mult
        if mult is None or sl_pct <= 0:
            self.log.warning(
                f"[CHAIN_X2_SKIP] symbol={self.cfg.symbol} step={step} "
                f"volatility unknown (atr_pct={atr_pct}, sl_pct={sl_pct}) "
                f"— x2 off, plain chain"
            )
            return False
        if mult < mult_required:
            self.log.info(
                f"[CHAIN_X2_SKIP] symbol={self.cfg.symbol} step={step} "
                f"atr_pct={atr_pct:.3f}% sl_pct={sl_pct:.3f}% "
                f"sl/atr={mult:.2f} < {mult_required:.2f} — volatile: "
                f"x2 off, plain chain"
            )
            return False
        return True

    def _chain_x2_sizing(
        self, P: float, N: float, net_realized: float, U_eff: float,
        new_dir: str,
    ) -> Optional[Tuple[float, float, float, float, float, float, float]]:
        """fee_addon_x2: позиция k+1 = 2 x |S_total_k| (без конфиг-капа).

        Удваивается НЕ ордер, а итоговая ПОЗИЦИЯ после разворота:
            |S_total_{k+1}| = 2 x |S_total_k|
            q = S_total_{k+1} - N   (по модулю = |S_total_{k+1}| + |N|)
        Поэтому ноги растут 8 → 16 → 32 → …, а объём рыночного ордера на шаге
        больше итоговой ноги (он закрывает старую и открывает новую). Потолок
        max_position_notional_usd здесь намеренно НЕ применяется: он резал
        именно ордер, из-за чего нетто после разворота не росло. Жёсткие
        границы (биржа/маржа) проверяются в _open_reverse_position_chain.
        TP на удерживаемом нетте S_total покрывает:
            L = max(0, -(net_realized + U_eff))   — накопленный убыток цикла
            fees = taker*|q|*P + maker*|S_total|*P — вход (taker) + TP-выход (maker)
            addon = (chain_addon_per_10usd/10) * |S_total|*P — 0.02 → 0.2% позиции
            w = (L + fees + addon) / (|S_total|*P)
        Возвращает тот же кортеж, что `_reverse_sizing`.
        """
        try:
            P = float(P); N = float(N)
            nr = float(net_realized or 0.0); U = float(U_eff or 0.0)
        except (TypeError, ValueError):
            return None
        if P <= 0 or abs(N) <= 0:
            return None
        taker = float(getattr(self.cfg, "taker_fee_pct", 0.05) or 0.0) / 100.0
        maker = float(getattr(self.cfg, "maker_fee_pct", 0.02) or 0.0) / 100.0
        addon_per = float(getattr(self.cfg, "chain_addon_per_10usd", 0.02) or 0.0)

        cur_notional = abs(N) * P
        pos_notional = 2.0 * cur_notional
        if pos_notional <= 0:
            return None
        pos_units = pos_notional / P
        S_total = pos_units if new_dir == "LONG" else -pos_units
        q = S_total - N
        order_notional = abs(q) * P
        if order_notional <= 0:
            return None
        net_notional = abs(S_total) * P

        loss = max(0.0, -(nr + U))
        fees_usd = taker * order_notional + maker * net_notional
        addon_usd = (addon_per / 10.0) * net_notional
        w = (loss + fees_usd + addon_usd) / net_notional
        T = P * (1.0 + w) if new_dir == "LONG" else P * (1.0 - w)
        return T, S_total, q, taker, maker, 0.0, w

    async def open_reverse_position(
        self,
        original_direction: str,
        original_entry: float,
        original_qty: float,
        sl_price: float,
        mode: Optional[str] = None,
        net_position: Optional[float] = None,
        net_realized: Optional[float] = None,
        step: Optional[int] = None,
        unrealized: Optional[float] = None,
        position_entry: Optional[float] = None,
    ) -> Optional[Tuple[float, float, float]]:
        """
        Разворот при срабатывании SL.

        net_position / net_realized / unrealized / position_entry — данные книги
        цикла (необязательные). Когда они доступны, используется ЕДИНЫЙ
        fee/profit-aware сайзинг и для 1-го reverse, и для шагов цепочки
        (см. _reverse_sizing / _open_reverse_position_chain): сайзинг считается
        от всего нетто N, уже-реализованного net_realized цикла и НЕреализованного
        U_eff книги на триггере P, чтобы вывести ВСЮ книгу в целевой профит
        p*|S_total|*T на T. Для 1-го reverse net_realized=0, N — знаковая исходная
        позиция, U_eff — её unrealized на триггере; step=None (cap цепочки не
        применяется). unrealized — unRealizedProfit с биржи, position_entry —
        entryPrice книги (для консистентного U_eff = N*(P-A)).
        При step=None (первый reverse) cap не применяется. Глубины цепочки нет
        (лимит шагов убран): новая нога открывается, пока её позволяет сайзинг и
        cumulative loss cap (max_position_loss_pct), иначе — возврат None, и
        вызывающий принудительно закрывает позицию. Если данные книги недоступны
        (net_position/net_realized не переданы) — legacy per-leg формула
        (обратная совместимость, в лог пишется path=legacy).

        Исходная позиция НЕ закрывается отдельным ордером. В обратную сторону
        отправляется рыночный ордер, оставляющий удерживаемый (хедж) объём.
        Объём хеджа, при котором обе ноги выходят в ноль на плановой цене
        P3_plan, считается от ожидаемого филла S по формуле

            held_plan = Qo * |E - S| / |S - P3_plan|,   P3_plan = S * (1 ∓ pct)

        где E = original_entry, S = sl_price, Qo = original_qty,
        pct = reverse_breakeven_pct / 100. Числитель — реализованный на
        развороте убыток исходной ноги, поэтому формула даёт истинный
        безубыток (старая Qo*|E-P3_plan|/|S-P3_plan| была больше ровно на Qo).
        Объём отправки send = held_plan + Qo (закрывает Qo и открывает
        held_plan нетто), но не больше биржевого maxQty (LOT_SIZE /
        MARKET_LOT_SIZE).

        После исполнения обратного ордера фактическая цена E_rev
        (avgPrice/fills) и фактический хедж Qh (реальный нетто-объём обратной
        позиции, fallback send - Qo) дают точную безубыточную цену

            reverse SHORT: P* = E_rev - Qo * |E - E_rev| / Qh
            reverse LONG : P* = E_rev + Qo * |E - E_rev| / Qh

        P* округляется по tickSize и проверяется по геометрии (SHORT: P* <
        E_rev, LONG: P* > E_rev); при нарушении — сдвиг на тик в прибыльную
        сторону, иначе биржевой TP не выставляется. TP обратной позиции
        ставится ровно на P* на весь оставшийся нетто-объём.

        Возвращает (entry_price, held_qty, tp_price), где tp_price = P*.
        """
        if mode is None:
            mode = self.cfg.mode

        # Причина, по которой реверс сознательно не открыт (например "dust").
        # main.py читает её, чтобы не делать бессмысленные retry 1/3..3/3.
        self.last_reverse_skip_reason = None

        # Единый fee/profit-aware сайзинг используется И для 1-го reverse, И для
        # шагов цепочки, когда доступны данные книги цикла. Для 1-го reverse
        # step не задан → cap цепочки не применяется (step=0 в chain-методе).
        if net_position is not None and net_realized is not None:
            return await self._open_reverse_position_chain(
                original_direction=original_direction,
                original_entry=original_entry,
                original_qty=original_qty,
                sl_price=sl_price,
                mode=mode,
                net_position=net_position,
                net_realized=net_realized,
                step=int(step or 0),
                unrealized=unrealized,
                position_entry=position_entry,
            )
        # Fallback: unified-входы недоступны → legacy per-leg формула.
        # ВАЖНО: для шагов ЦЕПОЧКИ (step>0) legacy недопустима — она считает
        # безубыток только текущей ноги и игнорирует уже накопленный убыток
        # цикла, из-за чего открывается крошечный хедж и цикл закрывается в
        # минус на TP. В таком случае ногу не открываем, caller финализирует
        # (принудительное закрытие / повтор).
        if step is not None and int(step) > 0:
            self.log.error(
                f"[REVERSE] chain step={step}: unified inputs unavailable "
                f"(net_position={net_position} net_realized={net_realized}) — "
                f"refusing legacy under-sized hedge"
            )
            return None
        self.log.warning(
            f"[REVERSE] unified inputs unavailable (step={step} "
            f"net_position={net_position} net_realized={net_realized}) — "
            f"using legacy per-leg sizing"
        )

        reverse_dir = "SHORT" if original_direction == "LONG" else "LONG"

        pct = float(getattr(self.cfg, "reverse_breakeven_pct", 0.5) or 0.5) / 100

        # Планировочный P3 от виртуального SL — нужен только для оценки объёма
        # отправки. Это ИСТИННЫЙ безубыток для ожидаемого филла на S: исходная
        # нога закрывается неттингом по S (реализованный убыток Qo*|E-S|), а
        # хедж должен вернуть его к P3_plan, поэтому
        #   held_plan = Qo * |E - S| / |S - P3_plan|.
        # Старая формула Qo*|E-P3_plan|/|S-P3_plan| давала ровно held_plan + Qo
        # и пересайзила отправку ровно на Qo.
        if original_direction == "LONG":
            p3_plan = sl_price * (1 - pct)
        else:
            p3_plan = sl_price * (1 + pct)

        held_qty = await self._adjust_qty(
            abs(original_entry - sl_price) / abs(sl_price - p3_plan) * original_qty, mode=mode
        )
        if held_qty <= 0:
            self.log.warning(f"[REVERSE] held qty={held_qty} <= 0, skipping reverse")
            return None
        send_qty = await self._adjust_qty(held_qty + original_qty, mode=mode)
        if send_qty <= 0:
            self.log.warning(f"[REVERSE] send qty={send_qty} <= 0, skipping reverse")
            return None

        # Биржевой cap по maxQty: send не может превышать максимум одного ордера.
        # Если cap срезал объём — реальный хедж равен send - Qo, а не расчётному Qh.
        cap_bound = False
        if mode == "live":
            await self._get_symbol_filters()
            max_qty = self._order_max_qty()
            if max_qty is not None and send_qty > max_qty:
                capped_send = await self._adjust_qty(max_qty, mode=mode)
                self.log.warning(
                    f"[REVERSE] send qty capped to exchange maxQty | "
                    f"requested={send_qty} capped={capped_send} maxQty={max_qty} "
                    f"planned_held={held_qty} orig_qty={original_qty}"
                )
                send_qty = capped_send
                held_qty = await self._adjust_qty(send_qty - original_qty, mode=mode)
                cap_bound = True
                if send_qty <= 0 or held_qty <= 0:
                    self.log.error(
                        f"[REVERSE] maxQty cap leaves no hedge | send={send_qty} "
                        f"held={held_qty} maxQty={max_qty} — skipping reverse"
                    )
                    return None

        mult = (held_qty / original_qty) if original_qty else 0.0
        f_in, f_out, p = self._reverse_fee_params()
        self.log.info(
            f"[REVERSE] sizing | dir={original_direction} E={original_entry} S={sl_price} "
            f"P3_plan={p3_plan} pct={pct * 100}% qty={original_qty} held={held_qty} "
            f"send={send_qty} mult={mult} N=None net_realized=None U_eff=None "
            f"A={original_entry} P={sl_price} T={p3_plan} |S_total|={held_qty} "
            f"q={send_qty} f_in={f_in} f_out={f_out} p={p} path=legacy"
        )

        if mode == "live":
            side = _direction_to_side(reverse_dir)
            try:
                await self._set_leverage()
                order = await self.client.futures_create_order(
                    symbol=self.cfg.symbol,
                    side=side,
                    type=ORDER_TYPE_MARKET,
                    quantity=send_qty,
                )
            except Exception as e:
                self.log.error(
                    f"[REVERSE] Failed to place reverse market order "
                    f"(side={side} qty={send_qty}): {e}",
                    exc_info=True,
                )
                return None
            # Разворот изменил позицию/баланс — кэши невалидны.
            self._invalidate_caches()
            entry_price = await self._get_fill_price(order, sl_price)
            self.log.info(
                f"[REVERSE] Sent {side} qty={send_qty} → held {reverse_dir} "
                f"qty={held_qty} @ {entry_price} (original stays open)"
            )
        else:
            entry_price = sl_price
            self.log.info(
                f"[PAPER] Reverse send {reverse_dir} qty={send_qty} → held={held_qty} "
                f"@ {entry_price} (original stays open)"
            )

        if entry_price is None or entry_price <= 0:
            self.log.error(
                f"[REVERSE] invalid reverse fill price={entry_price} — aborting TP"
            )
            return None

        # Фактический хедж после разворота: реальный нетто-объём обратной
        # позиции; если биржа недоступна (<=0) — расчётный send - Qo.
        fallback_held = send_qty - original_qty
        real_qty = await self._get_real_position_qty(reverse_dir)
        if real_qty > 0:
            qh = await self._adjust_qty(real_qty, mode=mode)
        else:
            qh = await self._adjust_qty(fallback_held, mode=mode)

        # Точка безубыточности объединённого PnL обеих ног по ФАКТИЧЕСКИМ
        # E_rev и Qh. Исходная нога сведена неттингом по E_rev (реализованный
        # убыток Qo*|E - E_rev|), поэтому:
        #   reverse SHORT: P* = E_rev - Qo*|E - E_rev| / Qh
        #   reverse LONG : P* = E_rev + Qo*|E - E_rev| / Qh
        # Это заменяет старый pct-ориентир P3 = E_rev*(1 ∓ pct) как TP.
        if reverse_dir == "SHORT":
            p3_ref = entry_price * (1 - pct)
        else:
            p3_ref = entry_price * (1 + pct)

        p_star = None
        tp_price = None
        tp_ok = False
        # FIX 2: хеджировать нечего — новую отслеживаемую ногу НЕ создаём
        # (held_qty=0 в возврате). Иначе caller открывал фантомную reverse-ногу
        # и перефинализировал строку по чужим биржевым филлам.
        no_hedge = False
        if qh <= 0:
            self.log.warning(
                f"[REVERSE] nothing to hedge (Qh={qh}) — no new leg | "
                f"dir={reverse_dir} E_rev={entry_price} E={original_entry} Qo={original_qty}"
            )
            no_hedge = True
            tp_price = await self._adjust_price(p3_ref, mode=mode)
        elif abs(original_entry - entry_price) <= 0:
            self.log.warning(
                f"[REVERSE] |E - E_rev| <= 0 — nothing to hedge, no new leg | "
                f"dir={reverse_dir} E={original_entry} E_rev={entry_price}"
            )
            no_hedge = True
            tp_price = await self._adjust_price(p3_ref, mode=mode)
        else:
            move = original_qty * abs(original_entry - entry_price) / qh
            p_star = entry_price - move if reverse_dir == "SHORT" else entry_price + move
            tp_price = await self._adjust_price(p_star, mode=mode)

            # Геометрия: для SHORT TP обязан быть ниже E_rev, для LONG — выше.
            # Округление по tickSize может схлопнуть его на/за E_rev — тогда
            # сдвигаем минимум на один тик в прибыльную сторону. Если и это
            # невозможно, TP не отправляем (маркет-исполнение недопустимо).
            def _correct_side(tp: float) -> bool:
                return tp < entry_price if reverse_dir == "SHORT" else tp > entry_price

            if not _correct_side(tp_price):
                tick = self._tick_size if mode == "live" else None
                if tick and tick > 0:
                    nudged = tp_price - tick if reverse_dir == "SHORT" else tp_price + tick
                    tp_price = await self._adjust_price(nudged, mode=mode)
                    self.log.warning(
                        f"[REVERSE] P* rounded to wrong side → nudged | dir={reverse_dir} "
                        f"E_rev={entry_price} raw_p_star={p_star} nudged_p_star={tp_price} tick={tick}"
                    )
            tp_ok = _correct_side(tp_price)
            if not tp_ok:
                self.log.error(
                    f"[REVERSE] P* on wrong side of actual fill — aborting TP | "
                    f"dir={reverse_dir} E_rev={entry_price} p_star={p_star} "
                    f"p_star_adj={tp_price} Qo={original_qty} Qh={qh}"
                )

            dist_pct = abs(entry_price - tp_price) / entry_price * 100 if entry_price else 0.0
            self.log.info(
                f"[REVERSE] be | E={original_entry} E_rev={entry_price} Qo={original_qty} "
                f"Qh={qh} P3={p3_ref} P*={tp_price} pct={pct * 100}% dist_pct={dist_pct} "
                f"N=None net_realized=None U_eff=None A={original_entry} P={sl_price} "
                f"T={p3_ref} |S_total|={qh} q={original_qty + qh} "
                f"f_in={f_in} f_out={f_out} p={p} path=legacy"
            )
            self.log.info(
                f"[REVERSE] hedge | planned={held_qty} actual={qh} "
                f"E={original_entry} E_rev={entry_price} S={sl_price} P*={tp_price}"
            )

        # TP закрывает ВСЮ оставшуюся позицию, чтобы не осталось небезубыточного
        # остатка для дампа по рынку. Берём фактический нетто-объём после
        # разворота; если он недоступен (<=0), падаем на расчётный send - Qo.
        step = self._step_size if (mode == "live" and self._step_size) else 0.0
        if real_qty > 0:
            adjusted_real = await self._adjust_qty(real_qty, mode=mode)
            tp_qty = min(adjusted_real, real_qty)
        else:
            tp_qty = qh
        if step > 0 and abs(tp_qty - fallback_held) > step:
            self.log.warning(
                f"[REVERSE] TP qty != send-Qo | tp_qty={tp_qty} "
                f"hedge_actual={qh} send_minus_orig={fallback_held} real_qty={real_qty}"
            )
        held_qty = tp_qty
        if no_hedge:
            # Сигнал caller'у «нога не добавлена» (FIX 2): не открывать
            # reverse-позицию в трекере и не перефинализировать строку.
            held_qty = 0.0

        # TP обратной позиции ровно на P* (или не ставим, если геометрия
        # невозможна/хеджировать нечего).
        if mode == "live" and held_qty > 0 and tp_ok and tp_price is not None:
            try:
                await self._place_tp_limit(reverse_dir, tp_price, held_qty)
                self.log.info(f"[REVERSE] TP placed | {reverse_dir} tp={tp_price} qty={held_qty}")
            except Exception as e:
                self.log.error(f"[REVERSE] Failed to place TP: {e}", exc_info=True)

        return entry_price, held_qty, tp_price

    async def _open_reverse_position_chain(
        self,
        original_direction: str,
        original_entry: float,
        original_qty: float,
        sl_price: float,
        mode: str,
        net_position: float,
        net_realized: float,
        step: int = 0,
        unrealized: Optional[float] = None,
        position_entry: Optional[float] = None,
    ) -> Optional[Tuple[float, float, float]]:
        """Шаг reverse-ЦЕПОЧКИ (и 1-й reverse при step=0): выводит книгу в профит.

        P — текущая цена триггера (виртуальный SL обратной ноги; для 1-го reverse
        step=0), N — знаковое нетто на бирже (positionAmt), net_realized — уже
        реализованный net-PnL цикла (для 1-го reverse = 0), U_eff — НЕреализованный
        PnL открытой книги на P = N*(P-A) при известном входе A, иначе unrealized
        с биржи. Новое плечо q противоположно N, а совокупная позиция S_total
        подбирается единой формулой (см. _reverse_sizing) так, чтобы на
        T = P*(1±w) весь цикл давал профит p*|S_total|*T с учётом комиссий:

            w         = reverse_breakeven_pct/100 + reverse_fee_buffer_pct/100
            T         = P*(1+w)  (новое плечо LONG) | P*(1-w) (новое плечо SHORT)
            f_in      = taker_fee_pct/100          # новая нога — market
            f_out     = taker_fee_pct/100          # консервативно taker-выход
            p         = reverse_profit_pct/100
            |S_total| = [ -(net_realized + U_eff) + f_in*|N|*P ]
                        / [ |T-P| - f_in*P - (f_out+p)*T ]
            S_total   = sign(new_leg) * |S_total|  # знаковое нетто ПОСЛЕ
            q         = S_total - N                # знаковый объём нового плеча

        FIX 1: без U_eff сайзинг не учитывал текущий убыток открытой позиции и
        цикл закрывался не в ноль, а в ≈ -1% номинала.

        Валидация: sign(q) == -sign(N) (либо N == 0), |q| > 0; |q| клампится по
        биржевому maxQty (при клампе точный ноль недостижим — warning). Возвращает
        (entry_price, held_qty, tp_price), где held_qty = |нетто после входа|, а
        TP (reduceOnly LIMIT) ставится на T на весь этот объём. held_qty == 0 —
        особая метка «нога не добавлена» (nothing to hedge / книга уже выходит в
        ноль на T): caller не должен открывать reverse в трекере.
        """
        try:
            P = float(sl_price or 0.0)
            N = float(net_position or 0.0)
            nr = float(net_realized or 0.0)
        except (TypeError, ValueError):
            self.log.warning(
                f"[REVERSE] chain invalid inputs | sl={sl_price} "
                f"N={net_position} net_realized={net_realized} — no new leg"
            )
            return None
        if P <= 0:
            self.log.warning(f"[REVERSE] chain invalid trigger P={P} — no new leg")
            return None
        try:
            U = float(unrealized) if unrealized is not None else 0.0
        except (TypeError, ValueError):
            U = 0.0
        try:
            A = float(position_entry) if position_entry is not None else 0.0
        except (TypeError, ValueError):
            A = 0.0

        # Направление нового плеча — противоположно знаку N (назад к исходной
        # стороне). При N == 0 падаем на противоположное original_direction.
        if N > 0:
            new_dir = "SHORT"
        elif N < 0:
            new_dir = "LONG"
        else:
            new_dir = "SHORT" if original_direction == "LONG" else "LONG"

        # step == 0 → это 1-й reverse (собственный аудит-лог [REVERSE] sizing/be
        # в дополнение к [REVERSE] chain).
        is_first = (step == 0)
        # unrealized открытой книги. Берём КОНСЕРВАТИВНУЮ оценку убытка: биржевой
        # unrealizedProfit может прийти нулевым/устаревшим (особенно на testnet,
        # где один аккаунт делят десятки ботов) — тогда сайзинг считает убыток
        # цикла почти нулевым, хедж получается крошечным и TP-выход НЕ закрывает
        # цикл в ноль (наблюдалось: цикл −3$ при хедже, посчитанном на −0.45$).
        # Поэтому если рассчитанный N*(P−A) того же знака и по модулю больше
        # биржевого U — доверяем ему; биржевой U берём, только когда он учитывает
        # реальный убыток не меньше расчётного (например, из-за проскальзывания).
        u_price = (N * (P - A)) if A > 0 else None
        if u_price is not None:
            if (abs(U) > 1e-9 and (U < 0) == (u_price < 0) and abs(U) >= abs(u_price)):
                U_eff = U
            else:
                U_eff = u_price
        else:
            U_eff = U
        # Ступенчатая цель по шагу цепочки (вариант B): 0.5, 0.5, 1, 2, 4, 8 % …
        w_step = reverse_w_pct_for_step(self.cfg, step)
        # fee_addon_x2: удвоение включается ТОЛЬКО с 5-й ноги (step >= 4).
        # Ноги 1–4 (включая первый reverse step=0) сайзятся обычной unified-
        # формулой, как в chain_mode=off; TP/SL/комиссии у них тоже обычные.
        is_x2 = chain_step_is_x2(self.cfg, step)
        # Волатильностный гейт: на шумном символе SL 0.5% стоит внутри ATR —
        # удваивать такую ногу нельзя (серии стопов = крупный убыток). Если
        # гейт не пропускает, нога считается обычной цепочкой (is_x2=False).
        # Без клиента (paper/юнит-тесты) мерить нечем — поведение прежнее.
        if is_x2 and getattr(self, "client", None) is not None:
            if not await self._x2_allowed_by_vol(step):
                is_x2 = False
        # Единый fee/profit-aware сайзинг: используется и для 1-го reverse, и для
        # шагов цепочки. None → сайзинг невозможен (denominator/|S_total| <= 0).
        if is_x2:
            sizing = self._chain_x2_sizing(P, N, nr, U_eff, new_dir)
        else:
            sizing = self._reverse_sizing(P, N, nr, U_eff, new_dir, w_pct=w_step)
        if sizing is None:
            return None
        T, S_total, q, f_in, f_out, p, w = sizing
        if is_x2:
            # [CHAIN_X2] по каждой ноге: шаг, позиция, ордер, TP%, убыток цикла.
            _loss = max(0.0, -(nr + U_eff))
            _pos_units = abs(S_total)
            _order_units = abs(q)
            _atr_pct = getattr(self, "_last_x2_atr_pct", None)
            _sl_mult = getattr(self, "_last_x2_sl_atr_mult", None)
            _vol = ""
            if _atr_pct:
                _vol = f" atr_pct={_atr_pct:.3f} sl_atr={(f'{_sl_mult:.2f}' if _sl_mult else '?')}"
            self.log.info(
                f"[CHAIN_X2] symbol={self.cfg.symbol} step={step} dir={new_dir} "
                f"pos_units={_pos_units:.6f} pos_usd={_pos_units * P:.2f} "
                f"order_units={_order_units:.6f} order_usd={_order_units * P:.2f} signed_q={q:.6f} "
                f"tp_pct={w * 100.0:.4f} T={T:.8f} P={P:.8f} "
                f"cycle_loss_usd={_loss:.6f} net_realized={nr:.6f} U_eff={U_eff:.6f}{_vol}"
            )
        # Итоговая цель TP. Если после фактического филла делается top-up до
        # требуемого нетто — цель пересчитывается от ФАКТИЧЕСКОГО входа (T2),
        # иначе остаётся плановая T от триггера P. Раньше T2 терялся и TP
        # ставился по цене, не соответствующей реальному нетто (недобор).
        T_target = T
        # Edge case: требуемое нетто того же знака, что и текущее, и не больше
        # его по модулю — книга уже выводится в ноль на T без новой ноги.
        # Не отправляем ордер, только ставим reduceOnly TP на |N| по T.
        if (N != 0 and (S_total > 0) == (N > 0) and abs(S_total) <= abs(N)):
            T_adj = await self._adjust_price(T, mode=mode)
            pos_dir = "LONG" if N > 0 else "SHORT"
            self.log.info(
                f"[REVERSE] chain | no new leg needed (book already reaches zero) "
                f"| step={step} N={N} net_realized={nr} U_eff={U_eff} A={A} "
                f"P={P} T={T_adj} |S_total|={abs(S_total)} q={q} "
                f"f_in={f_in} f_out={f_out} p={p} w={w}"
            )
            if mode == "live":
                try:
                    await self._get_symbol_filters()
                    tp_qty = await self._adjust_qty(abs(N), mode=mode)
                    if tp_qty > 0:
                        await self._place_tp_limit(pos_dir, T_adj, tp_qty)
                        self.log.info(
                            f"[REVERSE] chain TP (no new leg) placed | {pos_dir} "
                            f"tp={T_adj} qty={tp_qty}"
                        )
                except Exception as e:
                    self.log.error(
                        f"[REVERSE] chain no-leg TP placement failed: {e}",
                        exc_info=True,
                    )
            return P, 0.0, T_adj
        # S_total обязан быть на стороне нового плеча (иначе геометрия цикла
        # невыполнима: убыток/прибыль цикла не выводится в ноль этой стороной).
        if (S_total > 0) != (new_dir == "LONG"):
            self.log.warning(
                f"[REVERSE] chain geometry mismatch | dir={new_dir} N={N} "
                f"net_realized={nr} S_total={S_total} — no new leg"
            )
            return None

        # q = S_total - N уже посчитан unified-сайзингом.
        if abs(q) <= 0:
            self.log.warning(
                f"[REVERSE] chain zero q | step={step} N={N} S_total={S_total}"
            )
            return None
        # q обязано быть противоположно N (закрываем/переворачиваем нетто).
        if N != 0 and ((q > 0) == (N > 0)):
            self.log.warning(
                f"[REVERSE] chain sign mismatch | N={N} q={q} "
                f"(sign(q) != -sign(N)) — no new leg"
            )
            return None

        # ФЛОР НОТИОНАЛА НОВОЙ НОГИ. Биржа не даёт ни защитить, ни закрыть
        # позицию меньше MIN_NOTIONAL: reduceOnly-ордера отклоняются с -2022,
        # обычный MARKET — с -4164. В $10-режиме хедж часто выходит на $2–4
        # (LINK 0.37 ≈ $4.09, DOGE 28 ≈ $2.08), и такая нога «зависает»:
        # TP-лимит не поставить, рыночное закрытие не проходит. Поэтому, если
        # итоговое нетто меньше биржевого минимума, увеличиваем ногу до него.
        # Цена цели T от размера ноги не зависит (T = P*(1±w)), поэтому цикл
        # на той же цели даёт даже больший профит, а позиция становится
        # защищаемой и закрываемой.
        floor_applied = False
        if mode == "live":
            try:
                min_notional = await self._get_min_notional_usd()
                if min_notional > 0 and P > 0:
                    min_leg_qty = await self._adjust_qty_up(
                        min_notional * 1.02 / P, mode=mode
                    )
                    if min_leg_qty > 0 and abs(S_total) < min_leg_qty - 1e-12:
                        new_s = min_leg_qty if S_total > 0 else -min_leg_qty
                        self.log.warning(
                            f"[REVERSE] leg below minNotional — raised | step={step} "
                            f"old_net={S_total} new_net={new_s} "
                            f"notional≈${abs(S_total) * P:.2f} -> ${min_leg_qty * P:.2f} "
                            f"(minNotional=${min_notional:.2f})"
                        )
                        S_total = new_s
                        q = S_total - N
                        floor_applied = True
            except Exception as e:
                self.log.warning(f"[REVERSE] minNotional floor skipped: {e}")

        qty = abs(q)
        capped = False
        # Никаких потолков нотионала: единственный ограничитель риска —
        # max_position_loss_pct (просадка позиции) из дашборда. Размер ноги
        # задаёт сайзинг реверса; снизу остаётся только биржевой MIN_NOTIONAL
        # (флор выше), иначе позицию нельзя ни защитить, ни закрыть.
        if is_x2:
            # x2: округляем ордер ВВЕРХ, чтобы итоговое нетто было не меньше
            # удвоенного (round-down съедал часть ноги на шаге stepSize).
            qty = await self._adjust_qty_up(qty, mode=mode)
        elif floor_applied and not capped:
            # Флор считался «снизу»: округляем объём вверх, иначе хвост float
            # (0.9199999999999999 → 0.91) снова уводит ногу под minNotional.
            qty = await self._adjust_qty_up(qty, mode=mode)
        else:
            qty = await self._adjust_qty(qty, mode=mode)
        if qty <= 0:
            self.log.warning(f"[REVERSE] chain qty={qty} <= 0 — no new leg")
            return None

        # Хедж меньше MIN_NOTIONAL биржа не примет (обычный ордер -4164,
        # reduceOnly -2022). Реверс на пыли невозможен — оставляем остаток,
        # а не долбим биржу тремя попытками с трейсбеками.
        if await self._is_dust_notional(qty, P):
            min_notional = await self._get_min_notional_usd()
            self.log.warning(
                f"[REVERSE] hedge below minNotional — reversing impossible | "
                f"qty={qty} price={P} notional≈${qty * P:.4f} "
                f"< minNotional=${min_notional:.2f}; leaving residual"
            )
            self.last_reverse_skip_reason = "dust"
            await self.close_dust(original_direction, mode=mode)
            return None

        signed_qty = qty if q > 0 else -qty

        # MARKET-ордер нового плеча. Если объём больше биржевого maxQty на один
        # ордер — шлём несколькими частями суммарно на весь объём.
        side = _direction_to_side("LONG" if signed_qty > 0 else "SHORT")
        entry_price = P

        # Пред-проверка свободной маржи (ZEC #67693). Без неё нога с расчётной
        # маржой $24 при free=$15 уходила на биржу и получала -2019 17 раз за
        # минуту: ни нога не открывалась, ни рейт-лимит не экономился, а цикл
        # потом закрывался по cum-loss cap. Если маржи заведомо не хватает —
        # ордер не отправляем, caller закрывает цикл рынком без ретраев.
        if mode == "live" and REVERSE_MARGIN_PRECHECK:
            try:
                _lev = float(getattr(self.cfg, "leverage", 0) or 0)
                if _lev <= 0:
                    _lev = 1.0
                _free = float(await self.get_free_balance(mode))
                _need = qty * P / _lev
                _need *= 1.0 + max(0.0, REVERSE_MARGIN_PRECHECK_BUFFER_PCT) / 100.0
                # free == 0 трактуем как «неизвестно» (сбой balance API) и не
                # блокируем ногу: если маржи правда нет — биржа ответит -2019,
                # и caller всё равно закроет цикл без ретраев.
                if _need > 0 and 0 < _free < _need:
                    self.log.error(
                        f"[REVERSE] margin precheck failed — leg not sent | "
                        f"step={step} {new_dir} qty={qty} price={P} "
                        f"leverage={_lev:g} need≈${_need:.2f} free=${_free:.2f}"
                    )
                    _audit(
                        "reverse_margin_precheck", symbol=self.cfg.symbol,
                        step=step, qty=qty, need=round(_need, 4),
                        free=round(_free, 4), leverage=_lev,
                    )
                    self.last_reverse_skip_reason = "margin"
                    return None
            except Exception as e:
                self.log.warning(f"[REVERSE] margin precheck skipped: {e}")

        if mode == "live":
            try:
                await self._set_leverage()
                filled, vwap, chunks = await self._place_market_split(
                    side, qty, mode, fallback_price=P, round_up=is_x2
                )
                if filled <= 0:
                    raise RuntimeError("market split returned no fill")
                if filled < qty - 1e-9:
                    # не удалось отправить весь объём — цикл в ноль не выведется
                    capped = True
                if chunks > 1:
                    self.log.warning(
                        f"[REVERSE] chain market split | side={side} requested={qty} "
                        f"filled={filled} chunks={chunks} vwap={vwap:.8f}"
                    )
            except Exception as e:
                # -2019 «Margin is insufficient»: повторять бессмысленно — та же
                # свободная маржа не появится. Caller (main.py) закроет цикл
                # рынком, а не будет ретраить шаг на следующем тике.
                if getattr(e, "code", None) == -2019:
                    self.log.error(
                        f"[REVERSE] chain market order rejected -2019 "
                        f"(insufficient margin) | side={side} qty={qty} — no retry"
                    )
                    self.last_reverse_skip_reason = "margin"
                    _audit(
                        "reverse_margin_2019", symbol=self.cfg.symbol,
                        step=step, side=side, qty=qty,
                    )
                    return None
                self.log.error(
                    f"[REVERSE] chain market order failed | side={side} qty={qty}: {e}",
                    exc_info=True,
                )
                # Бан/лимит Binance — это НЕ отказ биржи по существу: ногу нельзя
                # считать «не открывшейся» и закрывать первую по SL. Caller
                # (main._defer_reverse_sl_for_rate_limit) отложит решение до
                # снятия бана. Иначе часовой бан срывает хедж и даёт SL-убыток.
                if is_ban_error(e) or is_rate_limit_error(e):
                    self.last_reverse_skip_reason = "rate_limit"
                    if getattr(e, "code", 0) == -4400:
                        self.log.warning(
                            f"[RATE_LIMIT] -4400 quantitative rule for {self.cfg.symbol} "
                            f"— reverse deferred (only reduceOnly allowed)"
                        )
                        _audit("quant_rule_4400", symbol=self.cfg.symbol, side=side, qty=qty)
                return None
            # Вход изменил позицию/баланс — кэши невалидны.
            self._invalidate_caches()
            if vwap and vwap > 0:
                entry_price = vwap
            signed_qty = filled if q > 0 else -filled
            qty = filled
        else:
            self.log.info(
                f"[PAPER] Reverse chain send {side} qty={qty} @ {entry_price}"
            )
        if entry_price is None or entry_price <= 0:
            self.log.error(
                f"[REVERSE] chain invalid fill price={entry_price} — aborting TP"
            )
            return None

        # Фактическое нетто после ордера. Без клампа = S_total; при клампе
        # используем реально достижимый объём (цикл в ноль не выводится).
        if is_x2 or capped:
            # Фактический нетто по филлу: для x2 округление/сплит могут дать
            # чуть больше плана, и TP должен закрывать именно реальную позицию.
            actual_net = N + signed_qty
        else:
            actual_net = S_total
        tp_qty = await self._adjust_qty(abs(actual_net), mode=mode)
        if tp_qty <= 0:
            self.log.warning(
                f"[REVERSE] chain TP qty={tp_qty} <= 0 | actual_net={actual_net}"
            )
            return None

        # Добор хеджа: если по ФАКТИЧЕСКОМУ входу требуемое нетто больше
        # достигнутого (проскальзывание между триггером и филлом), добавляем
        # недостающий объём — чтобы TP хеджа покрывал убыток первой ноги.
        # Ограничения: live, не кламплено, в пределах maxQty и потолка нотионала.
        # fee_addon_x2: размер ноги детерминирован (2 x предыдущая), добор до
        # «безубыточного» нетто здесь не нужен — пропускаем.
        if mode == "live" and not capped and not is_x2:
            try:
                _Uf = N * (entry_price - A) if A > 0 else U
                resize2 = self._reverse_sizing(entry_price, N, nr, _Uf, new_dir, w_pct=w_step)
                if resize2 is not None:
                    T2 = float(resize2[0])
                    S_req = float(resize2[1])
                    if (S_req > 0) == (new_dir == "LONG"):
                        need = abs(S_req) - abs(actual_net)
                        add_qty = await self._adjust_qty(need, mode=mode) if need > 0 else 0.0
                        if add_qty > 0:
                            side2 = _direction_to_side(new_dir)
                            add_filled, add_vwap, add_chunks = await self._place_market_split(
                                side2, add_qty, mode, fallback_price=entry_price
                            )
                            self._invalidate_caches()
                            if add_filled > 0:
                                fill2 = add_vwap if add_vwap and add_vwap > 0 else entry_price
                                prev = abs(actual_net)
                                tot = prev + add_filled
                                if tot > 0:
                                    entry_price = (entry_price * prev + fill2 * add_filled) / tot
                                actual_net = actual_net + (add_filled if new_dir == "LONG" else -add_filled)
                                tp_qty = await self._adjust_qty(abs(actual_net), mode=mode)
                                T_target = T2
                                T_adj = await self._adjust_price(T2, mode=mode)
                                self.log.warning(
                                    f"[REVERSE] top-up hedge added | dir={new_dir} add={add_filled} "
                                    f"chunks={add_chunks} net={actual_net} tp={T_adj} (to cover first-leg loss)"
                                )
            except Exception as e:
                self.log.warning(f"[REVERSE] top-up skipped: {e}")

        T_adj = await self._adjust_price(T_target, mode=mode)

        # Геометрия: LONG TP выше входа, SHORT — ниже. Округление по tickSize
        # может схлопнуть на/за вход — сдвигаем на тик в прибыльную сторону.
        def _tp_correct(tp: float) -> bool:
            return tp > entry_price if new_dir == "LONG" else tp < entry_price

        tp_ok = _tp_correct(T_adj)
        if not tp_ok:
            # Фактический филл ушёл от триггера P (проскальзывание/гэп): цель
            # T = P*(1±w) оказалась по убыточную сторону от реального входа.
            # Оставлять её нельзя — виртуальный TP сработает сразу при открытии
            # и закроет хедж по цене входа (цикл не выйдет в безубыток). Поэтому
            # пересчитываем цель от ФАКТИЧЕСКОГО входа.
            U_at_fill = N * (entry_price - A) if A > 0 else U
            if is_x2:
                resized = self._chain_x2_sizing(
                    entry_price, N, nr, U_at_fill, new_dir
                )
            else:
                resized = self._reverse_sizing(entry_price, N, nr, U_at_fill, new_dir, w_pct=w_step)
            if resized is not None:
                T_recalc = await self._adjust_price(resized[0], mode=mode)
                if _tp_correct(T_recalc):
                    self.log.warning(
                        f"[REVERSE] chain T recalculated from actual fill | dir={new_dir} "
                        f"entry={entry_price} P={P} old_T={T_adj} new_T={T_recalc}"
                    )
                    T_adj = T_recalc
                    tp_ok = True
        if not tp_ok:
            tick = self._tick_size if mode == "live" else None
            if tick and tick > 0:
                nudged = T_adj + tick if new_dir == "LONG" else T_adj - tick
                T_adj = await self._adjust_price(nudged, mode=mode)
            tp_ok = _tp_correct(T_adj)
        if not tp_ok:
            self.log.error(
                f"[REVERSE] chain T on wrong side of fill — TP skipped | "
                f"dir={new_dir} entry={entry_price} T={T_adj} N={N} S_total={S_total}"
            )

        # Наблюдаемость: ожидаемый PnL всего цикла, если TP реально исполнится на
        # T_adj. Если он отрицательный — хедж недобрал (cap/сайзинг) и цикл
        # закроется в минус даже как REVERSE_BE: логируем числа для диагностики.
        try:
            _exp_cycle = (
                nr + N * (entry_price - A)
                + actual_net * (T_adj - entry_price)
                - f_in * abs(q) * entry_price
                - f_out * tp_qty * T_adj
            )
            if _exp_cycle < -1e-9:
                self.log.warning(
                    f"[REVERSE] chain TP leaves cycle negative | step={step} "
                    f"expected={_exp_cycle:+.4f} T={T_adj} entry={entry_price} "
                    f"net={actual_net} q={q} nr={nr} N={N} A={A} capped={capped}"
                )
            else:
                self.log.info(
                    f"[REVERSE] chain TP expected_cycle_pnl={_exp_cycle:+.4f} "
                    f"step={step} T={T_adj}"
                )
        except Exception:
            pass

        mult = abs(q) / abs(N) if N else 0.0
        self.log.info(
            f"[REVERSE] chain | step={step} N={N} net_realized={nr} U_eff={U_eff} "
            f"A={A} P={P} T={T_adj} |S_total|={abs(S_total)} q={q} "
            f"f_in={f_in} f_out={f_out} p={p} w={w} mult={mult}"
        )
        if is_first:
            # 1-й reverse: сохраняем привычные аудит-строки [REVERSE] sizing/be,
            # добавляя в них unified-поля (fee/profit-aware сайзинг).
            self.log.info(
                f"[REVERSE] sizing | N={N} net_realized={nr} U_eff={U_eff} A={A} "
                f"P={P} T={T_adj} |S_total|={abs(S_total)} q={q} "
                f"f_in={f_in} f_out={f_out} p={p} w={w} mult={mult} path=unified"
            )
            self.log.info(
                f"[REVERSE] be | E={original_entry} E_rev={entry_price} "
                f"Qo={original_qty} Qh={tp_qty} P={P} T={T_adj} "
                f"N={N} net_realized={nr} U_eff={U_eff} A={A} "
                f"|S_total|={abs(S_total)} q={q} f_in={f_in} f_out={f_out} "
                f"p={p} w={w} mult={mult} path=unified"
            )

        if mode == "live" and tp_qty > 0 and tp_ok:
            try:
                await self._place_tp_limit(new_dir, T_adj, tp_qty)
                self.log.info(
                    f"[REVERSE] chain TP placed | {new_dir} tp={T_adj} qty={tp_qty}"
                )
            except Exception as e:
                self.log.error(f"[REVERSE] chain TP placement failed: {e}", exc_info=True)

        return entry_price, tp_qty, T_adj

    async def _cancel_limit_entry_best_effort(self, order_id: int) -> None:
        """Тихо снимает рабочий лимитный вход (при отмене задачи/остановке)."""
        try:
            await asyncio.shield(
                self.client.futures_cancel_order(
                    symbol=self.cfg.symbol, orderId=int(order_id)
                )
            )
            self.log.info(f"[MANUAL] Limit entry cancelled on abort | orderId={order_id}")
        except Exception as e:
            self.log.warning(
                f"[MANUAL] Limit entry cancel on abort failed | orderId={order_id}: {e}"
            )

    async def _wait_limit_entry_fill(
        self,
        order_id: int,
        requested_qty: float,
        limit_price: float,
        cancel_cb=None,
        ttl_sec_override: Optional[float] = None,
    ) -> Tuple[float, float, str, str]:
        """Ждёт исполнения лимитного входа, опрашивая биржу.

        Возвращает (filled_qty, fill_price, outcome, detail):
          outcome="filled"    — есть исполненный объём (полный или частичный);
          outcome="cancelled" — снят/истёк без исполнения;
          outcome="failed"    — отклонён биржей.
        cancel_cb() -> bool запрашивает отмену (пользователь/режим/остановка).
        ttl_sec_override — индивидуальный TTL ожидания лимита (сек) из заявки
          (например, рекомендация Claude «1-2 часа» → 5400); если не задан,
          используется env MANUAL_LIMIT_TTL_SEC.
        """
        try:
            poll_sec = float(os.getenv("MANUAL_LIMIT_POLL_SEC", "1") or "1")
        except (TypeError, ValueError):
            poll_sec = 1.0
        poll_sec = max(0.5, min(poll_sec, 5.0))
        ttl_sec = 0.0
        if ttl_sec_override is not None:
            try:
                candidate = float(ttl_sec_override)
                if math.isfinite(candidate) and candidate > 0:
                    ttl_sec = candidate
            except (TypeError, ValueError):
                ttl_sec = 0.0
        if ttl_sec <= 0:
            try:
                ttl_sec = float(os.getenv("MANUAL_LIMIT_TTL_SEC", "0") or "0")
            except (TypeError, ValueError):
                ttl_sec = 0.0
        started = time.monotonic()
        last_status = None
        last_cancel_sent = 0.0

        try:
            while True:
                try:
                    order = await self.client.futures_get_order(
                        symbol=self.cfg.symbol, orderId=int(order_id)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.log.warning(
                        f"[MANUAL] limit order #{order_id} status poll failed: {e}"
                    )
                    await asyncio.sleep(poll_sec)
                    continue

                status = str((order or {}).get("status") or "").upper()
                try:
                    executed = float((order or {}).get("executedQty") or 0.0)
                except (TypeError, ValueError):
                    executed = 0.0
                try:
                    avg = float((order or {}).get("avgPrice") or 0.0)
                except (TypeError, ValueError):
                    avg = 0.0

                if status != last_status:
                    self.log.info(
                        f"[LIVE] Limit entry status | orderId={order_id} status={status} "
                        f"executed={executed}/{requested_qty} avg={avg} price={limit_price}"
                    )
                    last_status = status

                if status == "FILLED":
                    if avg <= 0:
                        avg = await self._get_fill_price(order, limit_price)
                    filled_qty = executed if executed > 0 else requested_qty
                    return filled_qty, (avg if avg > 0 else limit_price), "filled", ""

                if status in ("CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
                    if executed > 1e-12:
                        if avg <= 0:
                            avg = await self._get_fill_price(order, limit_price)
                        self.log.warning(
                            f"[LIVE] Limit entry {status} with partial fill | "
                            f"orderId={order_id} executed={executed} avg={avg} — "
                            f"tracking the filled part"
                        )
                        return executed, (avg if avg > 0 else limit_price), "filled", f"partial:{status}"
                    if status == "REJECTED":
                        reason = str(order.get("rejectReason") or "limit_rejected")
                        return 0.0, 0.0, "failed", reason
                    return 0.0, 0.0, "cancelled", f"limit_{status.lower()}"

                # NEW / PARTIALLY_FILLED / PENDING_CANCEL
                want_cancel = False
                cancel_reason = "cancelled"
                now = time.monotonic()
                if cancel_cb is not None:
                    try:
                        want_cancel = bool(await cancel_cb())
                    except Exception as e:
                        self.log.debug(f"[MANUAL] limit cancel check failed: {e}")
                if not want_cancel and ttl_sec > 0 and (now - started) >= ttl_sec:
                    want_cancel = True
                    cancel_reason = "limit_expired"
                if want_cancel:
                    if status != "PENDING_CANCEL" and (now - last_cancel_sent) >= 5.0:
                        last_cancel_sent = now
                        try:
                            await self.client.futures_cancel_order(
                                symbol=self.cfg.symbol, orderId=int(order_id)
                            )
                            self.log.info(
                                f"[MANUAL] Limit entry cancel sent | orderId={order_id} "
                                f"status={status} executed={executed} reason={cancel_reason}"
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            self.log.warning(
                                f"[MANUAL] Limit entry cancel failed | orderId={order_id}: {e}"
                            )
                    await asyncio.sleep(poll_sec)
                    continue
                await asyncio.sleep(poll_sec)
        except asyncio.CancelledError:
            # Задачу отменяют при остановке: нельзя оставлять биржевой лимит
            # без присмотра. Снимаем его best-effort перед пробросом отмены.
            try:
                order = await asyncio.shield(
                    self.client.futures_get_order(
                        symbol=self.cfg.symbol, orderId=int(order_id)
                    )
                )
                st = str((order or {}).get("status") or "").upper()
                ex = float((order or {}).get("executedQty") or 0.0)
                if st not in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED") and ex <= 1e-12:
                    await self._cancel_limit_entry_best_effort(order_id)
            except Exception:
                await self._cancel_limit_entry_best_effort(order_id)
            raise

    # ------------------------------------------------------------------ #
    #  Public API                                                          #
    # ------------------------------------------------------------------ #

    async def open_position(
        self, signal: Signal,
        recovery_target: Optional[float] = None,
        mode: Optional[str] = None,
        dust_offset_qty: float = 0.0,
        notional_usd: Optional[float] = None,
        tp1_close_pct_override: Optional[float] = None,
        manual_sl_pct: Optional[float] = None,
        manual_tp_pct: Optional[float] = None,
        entry_order_type: str = "market",
        entry_limit_price: Optional[float] = None,
        limit_placed_cb=None,
        limit_cancel_cb=None,
        limit_ttl_sec: Optional[float] = None,
    ) -> Optional[Tuple[float, float]]:
        """Открывает позицию.

        dust_offset_qty — знаковое смещение объёма ордера под «пыль» на бирже:
        положительное, если остаток в ту же сторону (его нельзя ни защитить TP,
        ни закрыть рынком — см. guard в main.py), отрицательное, если в
        противоположную. Итоговая позиция на бирже должна равняться плановой
        qty, поэтому ордер шлётся на qty - dust_offset_qty, а TP/SL и учёт
        считаются по полному размеру qty (остаток + новая часть).

        notional_usd — явный размер позиции в USDT (нотионал, НЕ маржа) для
        ручного входа: qty = notional / entry, обычные position_size_* проверки
        пропускаются, а недобор до minNotional отклоняется, а не поднимается.
        manual_sl_pct/manual_tp_pct — пересчёт SL/TP от фактической цены входа.

        entry_order_type="limit" + entry_limit_price — ручной лимитный вход:
        ордер ставится на бирже по цене лимита и ждёт исполнения (GTC), пока
        не исполнится или его не отменят (limit_cancel_cb / остановка/смена
        режима / TTL limit_ttl_sec). После исполнения SL/TP и трекер получают
        фактическую цену.
        """
        self.last_open_error = None
        if mode is None:
            mode = self.cfg.mode
        # Перечитываем YAML перед каждым входом: дашборд пишет правки в файл,
        # бот применяет их без рестарта (размер, лимиты, уровни новых позиций).
        if self.config_path:
            try:
                reload_config_if_changed(self.cfg, self.config_path, self.log)
            except Exception as e:
                self.log.warning(f"[CONFIG] hot reload before entry failed: {e}")
        balance = await self.get_balance(mode)
        is_recovery = recovery_target is not None

        # -4400 «only reduceOnly» появляется, когда по символу уже есть биржевая
        # позиция (в т.ч. «фантом» без трекера). Новый обычный вход не пройдёт —
        # пропускаем сигнал, не отправляя ордер.
        if mode == "live" and not is_recovery:
            real_qty = await _exchange_position_qty(self)
            if abs(real_qty) > 1e-9:
                self.log.warning(
                    f"[ENTRY] skip: exchange position already open | "
                    f"symbol={self.cfg.symbol} qty={real_qty}"
                )
                _audit("entry_skip_exchange_position", symbol=self.cfg.symbol, qty=real_qty)
                return None

        # Пока не исполнился/не отменён manual limit entry order (лимитный
        # ордер на бирже, но позиции ещё нет), новые автоматические входы по
        # тому же символу запрещены. Иначе во время ожидания лимита открывается
        # вторая нога параллельно (позиция ещё не появилась в трекере, поэтому
        # гейт выше не сработал).
        manual_limit_entry_id = getattr(self, "manual_limit_entry_id", None)
        if manual_limit_entry_id is not None:
            self.log.info(
                f"[ENTRY] skip: manual limit entry order #{manual_limit_entry_id} "
                f"pending on {self.cfg.symbol}"
            )
            _audit(
                "entry_skip_manual_limit_pending",
                symbol=self.cfg.symbol,
                manual_limit_entry_id=manual_limit_entry_id,
            )
            return None

        # Effective SL distance actually used for the position: the ATR-based SL
        # from the signal when use_fixed_tp_sl=false, otherwise the fixed sl_pct.
        # Sizing uses this so qty * |entry - sl| matches the configured risk budget.
        if (signal.entry_price > 0 and signal.sl_price > 0
                and not getattr(self.cfg, "use_fixed_tp_sl", False)):
            effective_sl_price = signal.sl_price
        elif signal.entry_price > 0:
            if signal.direction == "LONG":
                effective_sl_price = signal.entry_price * (1 - self.cfg.sl_pct / 100)
            else:
                effective_sl_price = signal.entry_price * (1 + self.cfg.sl_pct / 100)
        else:
            effective_sl_price = signal.sl_price
        sl_distance = abs(signal.entry_price - effective_sl_price)
        sl_distance_pct = (sl_distance / signal.entry_price * 100) if signal.entry_price > 0 else 0.0

        # position_size_pct: МАРЖА = % от СВОБОДНОГО депозита, позиция = маржа ×
        # плечо. Приоритет ниже position_size_usd: явный USD-размер перебивает
        # процент. Открытые позиции не учитываются — для live берётся
        # availableBalance (он уже без маржи под открытые позиции), для testnet
        # это paper_balance.
        #
        # Раньше ветка была ограничена BOT_ENV == "live", из-за чего в testnet
        # поле молча игнорировалось: массовое задание размера из дашборда
        # записывало значение, а боты продолжали считать размер по
        # fixed_risk_usd / risk_pct. Убираем гейт — семантика теперь одинаковая
        # в обоих окружениях. Размер действует только на НОВЫЕ позиции:
        # открытая позиция и её reverse-цепочка размер не меняют, он зафиксирован
        # при входе (см. sizing ниже).
        pct_margin = 0.0
        pct_free_balance = 0.0
        if (not is_recovery and notional_usd is None
                and self.cfg.position_size_usd <= 0):
            try:
                pct = float(getattr(self.cfg, "position_size_pct", 0.0) or 0.0)
            except (TypeError, ValueError):
                pct = 0.0
            if pct > 0:
                pct_free_balance = await self.get_free_balance(mode)
                if pct_free_balance <= 0:
                    # FAIL-CLOSED: размер задан, но базы для расчёта нет.
                    # Раньше здесь был «fallback to legacy sizing», и на live это
                    # давало непредсказуемый нотионал (например $20 вместо $5).
                    self.log.warning(
                        "[LIVE] position_size_pct set but free balance unavailable "
                        f"(${pct_free_balance:.2f}) — skipping entry (fail-closed)"
                    )
                    return None
                margin = pct_free_balance * pct / 100
                # Нижний порог нотионала: процент от малого свободного депозита
                # не должен уходить ниже MIN_NOTIONAL биржи, иначе ордер отклонят.
                min_notional = await self._get_min_notional_usd()
                min_margin = (min_notional / self.cfg.leverage) if min_notional > 0 else 0.0
                if min_margin > 0 and margin < min_margin:
                    if min_margin <= pct_free_balance:
                        margin = math.ceil(min_margin * 100) / 100
                        self.log.info(
                            f"[LIVE] position_size_pct below minNotional "
                            f"(floor=${min_notional:.2f}) — margin bumped to ${margin:.2f}"
                        )
                    else:
                        # FAIL-CLOSED: даже минимальный лот не покрывается
                        # свободной маржой — вход не открываем (раньше уходили
                        # в legacy sizing и получали ордер, который биржа отклонит).
                        self.log.warning(
                            f"[LIVE] position_size_pct below minNotional "
                            f"(floor=${min_notional:.2f}) and free balance "
                            f"${pct_free_balance:.2f} too low — skipping entry (fail-closed)"
                        )
                        return None
                else:
                    margin = round(margin, 2)
                pct_margin = margin if margin > 0 else 0.0

        if notional_usd is not None and notional_usd > 0:
            # Ручной вход: явный нотионал позиции в USDT (qty = notional / entry).
            raw_qty = float(notional_usd) / signal.entry_price
            self.log.info(
                f"[LIVE] Size by manual notional | notional=${notional_usd:.2f} "
                f"entry={signal.entry_price:.6f} qty={raw_qty:.6f}"
            )
        elif is_recovery:
            # Recovery FIRST — must size to cover debt, ignore fixed sizing
            # Recovery: qty = target_profit / (entry * tp1_pct%)
            # This ensures TP1 hit covers debt + bonus
            raw_qty = recovery_target / (signal.entry_price * self.cfg.tp1_pct / 100)
            # Check margin with leverage
            margin = raw_qty * signal.entry_price / self.cfg.leverage
            if margin > balance:
                self.log.warning(
                    f"[RECOVERY] Insufficient margin | "
                    f"required=${margin:.2f} balance=${balance:.2f} "
                    f"target={recovery_target:.4f} qty={raw_qty:.6f}"
                )
                return None
        elif self.cfg.position_size_usd > 0:
            # МАРЖА в USD (ручной объём из UI): позиция = margin * leverage.
            margin = self.cfg.position_size_usd
            raw_qty = (margin * self.cfg.leverage) / signal.entry_price
            self.log.info(
                f"[LIVE] Size by position_size_usd(margin) | margin=${margin:.2f} "
                f"leverage={self.cfg.leverage}x notional=~${margin * self.cfg.leverage:.2f} "
                f"entry={signal.entry_price:.6f} qty={raw_qty:.6f}"
            )
        elif pct_margin > 0:
            # МАРЖА = % от СВОБОДНОГО депозита (availableBalance): позиция = margin * leverage.
            margin = pct_margin
            raw_qty = (margin * self.cfg.leverage) / signal.entry_price
            self.log.info(
                f"[LIVE] Size by position_size_pct | free_margin=${pct_free_balance:.2f} "
                f"pct={self.cfg.position_size_pct}% margin=${margin:.2f} "
                f"leverage={self.cfg.leverage}x notional=~${margin * self.cfg.leverage:.2f} "
                f"entry={signal.entry_price:.6f} qty={raw_qty:.6f}"
            )
        elif _live_default_margin() > 0:
            # Глобальный дефолт live-окружения: маржа из LIVE_DEFAULT_MARGIN_USD.
            margin = _live_default_margin()
            raw_qty = (margin * self.cfg.leverage) / signal.entry_price
            self.log.info(
                f"[LIVE] Size by LIVE_DEFAULT_MARGIN_USD | margin=${margin:.2f} "
                f"leverage={self.cfg.leverage}x notional=~${margin * self.cfg.leverage:.2f} "
                f"entry={signal.entry_price:.6f} qty={raw_qty:.6f}"
            )
        elif self.cfg.margin_pct > 0:
            # margin_pct = % от депозита на маржу.
            # margin = round(balance * pct / 100, 1)  (до 1 знака после запятой).
            # Позиция = margin * leverage.
            margin = round(balance * self.cfg.margin_pct / 100, 1)
            raw_qty = (margin * self.cfg.leverage) / signal.entry_price
            self.log.info(
                f"[LIVE] Size by margin_pct | balance=${balance:.2f} "
                f"margin_pct={self.cfg.margin_pct}% margin=${margin:.2f} "
                f"notional=~${margin * self.cfg.leverage:.2f}"
            )
        elif self.cfg.fixed_notional_usd > 0:
            # fixed_notional_usd = МАРЖА (обеспечение).
            # Позиция = margin * leverage, чтобы удовлетворять minNotional.
            raw_qty = (self.cfg.fixed_notional_usd * self.cfg.leverage) / signal.entry_price
        elif self.cfg.fixed_qty > 0:
            raw_qty = self.cfg.fixed_qty
        elif self.cfg.fixed_risk_usd > 0:
            # Fixed loss in USD at SL: qty = risk_usd / |entry - effective_sl|
            if sl_distance > 0:
                raw_qty = self.cfg.fixed_risk_usd / sl_distance
            else:
                raw_qty = self.cfg.fixed_risk_usd / (signal.entry_price * self.cfg.sl_pct / 100)
        else:
            if sl_distance > 0 and balance > 0:
                # risk_pct of balance over the actual SL distance
                raw_qty = (balance * self.cfg.risk_pct / 100) / sl_distance
            else:
                if balance <= 0:
                    self.log.warning(
                        f"[RISK] Balance unavailable (${balance}) — falling back to "
                        f"sl_pct={self.cfg.sl_pct}% for sizing"
                    )
                raw_qty = calc_quantity(
                    balance=balance,
                    risk_pct=self.cfg.risk_pct,
                    sl_pct=self.cfg.sl_pct,
                    entry_price=signal.entry_price,
                    leverage=self.cfg.leverage,
                )
        # Никаких потолков нотионала: размер определяется сайзингом (маржа/риск),
        # а единственный ограничитель риска — max_position_loss_pct (просадка
        # позиции) из дашборда, который применяет CumLossCap.
        qty = await self._adjust_qty(raw_qty, mode=mode)

        # minNotional: если расчётный объём ниже биржевого минимума, поднимаем
        # qty ровно до допустимого — иначе ордер отклонится с -4164/-2022.
        if mode == "live" and qty > 0 and signal.entry_price > 0:
            min_notional = await self._get_min_notional_usd()
            entry_px = float(signal.entry_price)
            if min_notional > 0:
                if qty * entry_px < min_notional:
                    if notional_usd is not None:
                        msg = (
                            f"Manual volume ${float(notional_usd):.2f} is below "
                            f"minNotional ${min_notional:.2f} (qty={qty} entry={entry_px})"
                        )
                        self.log.warning(f"[LIVE] {msg} — skipping entry")
                        self.last_open_error = msg
                        return None
                    need = min_notional / entry_px
                    try:
                        step = float(self._step_size or 0.0)
                    except (TypeError, ValueError):
                        step = 0.0
                    if step > 0:
                        need = math.ceil(need / step) * step
                    bumped_qty = await self._adjust_qty(need, mode=mode)
                    bumped_notional = bumped_qty * entry_px
                    if bumped_qty <= 0 or bumped_notional < min_notional:
                        self.log.warning(
                            f"[LIVE] cannot reach minNotional ${min_notional:.2f} | "
                            f"qty={bumped_qty} notional≈${bumped_notional:.4f} — "
                            f"skipping entry"
                        )
                        return None
                    self.log.info(
                        f"[LIVE] qty raised to minNotional | {qty} -> {bumped_qty} "
                        f"notional≈${bumped_notional:.2f} minNotional=${min_notional:.2f}"
                    )
                    qty = bumped_qty

        # Dust-остаток на бирже, который нельзя защитить/закрыть ордером.
        # Следующий вход его неттит: шлём ордер только на разницу, чтобы
        # итоговая позиция совпала с плановой (а не удвоилась, как было с
        # SUIUSDT 04.11: dust 3.6 + новая нога 5.5 = 9.1 на бирже при двух
        # строках в БД). Если новая часть меньше minNotional — вход пропускаем:
        # такую ногу всё равно не получится ни защитить, ни закрыть.
        order_qty = qty
        apply_dust = False
        dust = 0.0
        if mode == "live" and abs(dust_offset_qty) > 0:
            try:
                dust = float(dust_offset_qty)
            except (TypeError, ValueError):
                dust = 0.0
            if not math.isfinite(dust):
                dust = 0.0
        if dust != 0.0:
            apply_dust = True
            order_qty = await self._adjust_qty(qty - dust, mode=mode)
            entry_px = float(signal.entry_price or 0.0)
            min_notional = await self._get_min_notional_usd()
            if order_qty <= 0:
                self.log.warning(
                    f"[DUST] planned qty {qty:.6f} already covered by exchange "
                    f"residual {dust:+.6f} — entry skipped"
                )
                return None
            if (min_notional > 0 and entry_px > 0
                    and order_qty * entry_px < min_notional):
                msg = (
                    f"new part below minNotional after dust offset: "
                    f"order={order_qty:.6f} notional≈${order_qty * entry_px:.4f} "
                    f"< minNotional=${min_notional:.2f}"
                )
                self.log.warning(
                    f"[DUST] new part below minNotional after dust offset — "
                    f"entry skipped | planned={qty:.6f} dust={dust:+.6f} "
                    f"order={order_qty:.6f} notional≈${order_qty * entry_px:.4f} "
                    f"< minNotional=${min_notional:.2f}"
                )
                self.last_open_error = msg
                return None
            self.log.info(
                f"[DUST] offset applied | exchange={dust:+.6f} planned_total={qty:.6f} "
                f"order={order_qty:.6f} notional≈${order_qty * entry_px:.2f}"
            )

        if qty > 0 and sl_distance > 0:
            self.log.info(
                f"[RISK] entry={signal.entry_price:.6f} sl={effective_sl_price:.6f} "
                f"sl_dist={sl_distance_pct:.3f}% qty={qty} "
                f"risk_usd=${qty * sl_distance:.4f}"
            )

        if qty <= 0:
            msg = (
                f"Calculated qty={raw_qty:.6f} rounds to 0 after stepSize adjustment "
                f"(stepSize={self._step_size})"
            )
            self.log.error(
                f"[LIVE] {msg} — skipping order. "
                f"Increase risk_pct or reduce leverage."
            )
            self.last_open_error = msg
            return None

        # tp1_close_pct — обычная логика конфига. x2 больше не форсирует 100%
        # на первой ноге: формула включается только с 5-й ноги, а частичные TP
        # на ногах 1–4 разрешены (как в chain_mode=off).
        tp1_close_pct = 100.0 if is_recovery else self.cfg.tp1_close_pct
        if tp1_close_pct_override is not None:
            tp1_close_pct = float(tp1_close_pct_override)

        if mode == "live":
            await self._set_leverage()
            is_limit_entry = str(entry_order_type or "market").strip().lower() == "limit"
            if is_limit_entry:
                if (entry_limit_price is None
                        or not math.isfinite(float(entry_limit_price))
                        or float(entry_limit_price) <= 0):
                    self.last_open_error = "invalid_limit_price"
                    return None
                limit_px = await self._adjust_price(float(entry_limit_price), mode="live")
                if limit_px <= 0:
                    self.last_open_error = "invalid_limit_price"
                    return None
                self.manual_limit_entry_id = None
                try:
                    order = await self.client.futures_create_order(
                        symbol=self.cfg.symbol,
                        side=_direction_to_side(signal.direction),
                        type=ORDER_TYPE_LIMIT,
                        timeInForce=TIME_IN_FORCE_GTC,
                        price=limit_px,
                        quantity=order_qty,
                    )
                    order_id = int((order or {}).get("orderId") or 0)
                    if order_id <= 0:
                        self.last_open_error = "limit_order_no_id"
                        return None
                    self.manual_limit_entry_id = order_id
                    _audit(
                        "entry_limit_placed", symbol=self.cfg.symbol,
                        direction=signal.direction, qty=order_qty,
                        price=limit_px, orderId=order_id,
                    )
                    self._invalidate_caches()
                    self.log.info(
                        f"[LIVE] Limit entry order placed | {signal.direction} {self.cfg.symbol} "
                        f"qty={order_qty} price={limit_px} orderId={order_id}"
                        f"{' [RECOVERY]' if is_recovery else ''}"
                    )
                    if limit_placed_cb is not None:
                        try:
                            await limit_placed_cb({
                                "stage": "limit_placed",
                                "symbol": self.cfg.symbol,
                                "side": signal.direction,
                                "order_id": order_id,
                                "limit_price": limit_px,
                                "qty": order_qty,
                                "notional_usd": float(notional_usd or 0.0),
                                "status": str((order or {}).get("status") or "NEW"),
                            })
                        except Exception as e:
                            self.log.warning(
                                f"[MANUAL] limit progress callback failed | orderId={order_id}: {e}"
                            )
                    try:
                        fill_qty, fill_px, outcome, detail = await self._wait_limit_entry_fill(
                            order_id, order_qty, limit_px,
                            cancel_cb=limit_cancel_cb,
                            ttl_sec_override=limit_ttl_sec,
                        )
                    except Exception:
                        # Непредвиденная ошибка ожидания: не оставляем живой
                        # биржевой лимит без присмотра.
                        await self._cancel_limit_entry_best_effort(order_id)
                        raise
                finally:
                    self.manual_limit_entry_id = None
                if outcome == "cancelled":
                    self.last_open_error = f"limit_cancelled:{detail}" if detail else "limit_cancelled"
                    self.log.info(
                        f"[LIVE] Limit entry cancelled | orderId={order_id} detail={detail}"
                    )
                    return None
                if outcome != "filled":
                    self.last_open_error = f"limit_failed:{detail}" if detail else "limit_failed"
                    self.log.warning(
                        f"[LIVE] Limit entry failed | orderId={order_id} detail={detail}"
                    )
                    return None
                # Лимит исполнен (возможно, частично перед отменой остатка):
                # учитываем фактически набранный объём и цену исполнения.
                qty = fill_qty if fill_qty > 0 else qty
                entry_price = fill_px if fill_px > 0 else limit_px
                order = {"orderId": order_id, "status": "FILLED"}
                self._invalidate_caches()
                self.log.info(
                    f"[LIVE] Limit entry filled | {signal.direction} {self.cfg.symbol} "
                    f"orderId={order_id} qty={qty} entry={entry_price} detail={detail or 'ok'}"
                )
            else:
                order = await self.client.futures_create_order(
                    symbol=self.cfg.symbol,
                    side=_direction_to_side(signal.direction),
                    type=ORDER_TYPE_MARKET,
                    quantity=order_qty,
                )
                _audit("entry", symbol=self.cfg.symbol, direction=signal.direction, qty=order_qty, orderId=(order or {}).get("orderId"))
                # Вход изменил позицию/баланс — кэши невалидны.
                self._invalidate_caches()
                entry_price = await self._get_fill_price(order, signal.entry_price)
                self.log.info(
                    f"[LIVE] Market order placed | {signal.direction} {self.cfg.symbol} "
                    f"qty={qty} entry≈{entry_price}"
                    f"{' [RECOVERY]' if is_recovery else ''}"
                )
            # Verify position exists on exchange before continuing
            # Retry up to 3 times with 1s delay — position may appear with slight delay
            real_qty = 0.0
            for attempt in range(3):
                await asyncio.sleep(1.0)
                # Свежий опрос на каждой попытке — кэш не должен маскировать
                # задержку появления позиции на бирже.
                self._invalidate_position_cache()
                real_qty = await self._get_real_position_qty(signal.direction)
                if real_qty > 0:
                    break
            if real_qty < 0.000001:
                self.log.error(
                    f"[LIVE] Position verification failed | "
                    f"order sent but no position found on exchange. "
                    f"qty={qty} direction={signal.direction} order_status={order.get('status')}"
                )
                self.last_open_error = "position_not_found_after_fill"
                return None
            if real_qty < qty * 0.9:
                self.log.warning(
                    f"[LIVE] Position partially filled | "
                    f"requested={qty:.6f} actual={real_qty:.6f} ({real_qty/qty*100:.1f}%)"
                )
                # Use actual qty from exchange
                qty = real_qty
                entry_price = await self._get_real_position_entry(signal.direction) or entry_price

            if apply_dust and real_qty > 0:
                # На бирже теперь dust + новая часть. Учёт ведём по фактическому
                # нетто и средней цене входа биржи — иначе трекер разойдётся с
                # биржей по объёму и PnL (пыль входит в среднюю цену).
                qty = real_qty
                entry_price = await self._get_real_position_entry(signal.direction) or entry_price

            # Вход меньше MIN_NOTIONAL защитить/закрыть обычными ордерами нельзя
            # (-2022 на reduceOnly, -4164 на market). Не заводим такую позицию
            # в трекере: оставляем остаток и выходим, иначе каждая свеча будет
            # повторять ошибку TP.
            if await self._is_dust_notional(qty, entry_price):
                min_notional = await self._get_min_notional_usd()
                self.log.warning(
                    f"[LIVE] Entry below minNotional | qty={qty} "
                    f"notional≈${qty * entry_price:.4f} "
                    f"< minNotional=${min_notional:.2f} — not tracking it (residual stays)"
                )
                await self.close_dust(signal.direction)
                return None

            if is_recovery:
                # Recalculate TP to cover target profit
                # target_profit = qty * price_move → price_move = target_profit / qty
                target = recovery_target
                price_move = target / qty
                if signal.direction == "LONG":
                    tp1_price = entry_price + price_move
                else:
                    tp1_price = entry_price - price_move
                adjusted_tp1 = await self._adjust_price(tp1_price, mode="live")
                adjusted_sl = await self._adjust_price(signal.sl_price, mode="live")
                self.log.info(
                    f"[RECOVERY] Orders | target_profit={target:.4f} "
                    f"tp1_price={tp1_price:.4f} sl_price={signal.sl_price:.4f} "
                    f"qty={qty:.6f} entry={entry_price:.4f}"
                )
                await self._place_sl(signal.direction, adjusted_sl, qty=qty)
                await self._place_tp_limit(signal.direction, adjusted_tp1, qty)
                await self._place_exchange_backstop(signal.direction, adjusted_sl, qty=qty)
                return entry_price, qty, tp1_price
            else:
                order_sl = signal.sl_price
                order_tp1 = signal.tp1_price
                order_tp2 = signal.tp2_price
                if manual_sl_pct is not None or manual_tp_pct is not None:
                    sl_pct = float(manual_sl_pct if manual_sl_pct is not None else self.cfg.sl_pct)
                    tp_pct = float(manual_tp_pct if manual_tp_pct is not None else self.cfg.tp1_pct)
                    if signal.direction == "LONG":
                        order_sl = entry_price * (1.0 - sl_pct / 100.0)
                        order_tp1 = entry_price * (1.0 + tp_pct / 100.0)
                    else:
                        order_sl = entry_price * (1.0 + sl_pct / 100.0)
                        order_tp1 = entry_price * (1.0 - tp_pct / 100.0)
                    order_tp2 = order_tp1
                    self.log.info(
                        f"[MANUAL] SL/TP recomputed from fill | entry={entry_price:.6f} "
                        f"sl={order_sl:.6f} ({sl_pct}%) tp1={order_tp1:.6f} ({tp_pct}%)"
                    )
                await self._place_all_orders(
                    direction=signal.direction,
                    total_qty=qty,
                    sl_price=order_sl,
                    tp1_price=order_tp1,
                    tp2_price=order_tp2,
                    tp1_close_pct_override=tp1_close_pct,
                )
            return entry_price, qty

        else:
            self.log.info(
                f"[PAPER] Would open {signal.direction} {self.cfg.symbol} "
                f"qty={qty} entry={signal.entry_price} "
                f"SL={signal.sl_price} TP1={signal.tp1_price} TP2={signal.tp2_price} "
                f"balance={balance:.2f} USDT"
            )
            if is_recovery:
                target = recovery_target
                price_move = target / qty
                if signal.direction == "LONG":
                    tp1_price = signal.entry_price + price_move
                else:
                    tp1_price = signal.entry_price - price_move
                return signal.entry_price, qty, tp1_price
            return signal.entry_price, qty

    async def close_partial(self, direction: str, qty: float, price: float, reason: str, mode: Optional[str] = None) -> bool:
        if mode is None:
            mode = self.cfg.mode
        if mode == "live":
            real_qty = await self._get_real_position_qty(direction)
            if real_qty == 0.0:
                self.log.warning(f"[LIVE] Partial close already executed by exchange | {reason}")
                return False
            self.log.info(f"[LIVE] Partial close confirmed | {reason} price≈{price}")
            return True
        else:
            self.log.info(f"[PAPER] Would close partial | {reason} qty={qty} price={price}")
            return True

    async def close_full(self, direction: str, qty: float, price: float, reason: str, mode: Optional[str] = None) -> bool:
        if mode is None:
            mode = self.cfg.mode
        if mode == "live":
            real_qty = await self._get_real_position_qty(direction)
            if real_qty == 0.0:
                self.log.warning(f"[LIVE] Close full already executed by exchange | {reason}")
                return False
            self.log.info(f"[LIVE] Full close confirmed | {reason} price≈{price}")
            return True
        else:
            self.log.info(f"[PAPER] Would close full | {reason} qty={qty} price={price}")
            return True

    async def close_dust(self, direction: str, mode: Optional[str] = None) -> bool:
        """Пылевой остаток (< MIN_NOTIONAL) биржевым ордером закрыть нельзя.

        Проверено на тестнете и подтверждено ответами Binance:
        * ``MARKET reduceOnly`` -> -2022 «ReduceOnly Order is rejected»;
        * обычный ``MARKET`` -> -4164 «notional must be no smaller than N»;
        * ``STOP_MARKET closePosition=true`` принимается, но для остатка 0.1
          биржа записала quantity=80.8 и при триггере продала 80.8, открыв
          встречную позицию на ~$81 (DOTUSDT, 26.10.2026 06:28).

        Поэтому НИКАКИХ ордеров не выставляем. Остаток безопасно игнорировать:
        в one-way режиме следующий вход неттится с ним и поглощает его, а до
        этого он не влияет на маржу (notional < MIN_NOTIONAL). Возвращаем
        False всегда — «позиция не закрыта», чтобы вызывающий код не считал
        остаток закрытым.
        """
        if mode is None:
            mode = self.cfg.mode
        if mode != "live" or self.client is None:
            return False

        # Троттлинг лога: остаток может висеть часами, а вызовы идут каждый тик.
        now = time.monotonic()
        if now - getattr(self, "_dust_log_ts", 0.0) < 1800.0:
            return False
        self._dust_log_ts = now

        try:
            real_qty = await self._get_real_position_qty(direction)
        except Exception as e:
            self.log.debug(f"[DUST] position check failed: {e}")
            return False
        if real_qty <= 0:
            return False

        try:
            ticker = await self.client.futures_symbol_ticker(symbol=self.cfg.symbol)
            price = float(ticker.get("price", 0) or 0)
        except Exception:
            price = 0.0

        min_notional = await self._get_min_notional_usd()
        notional = real_qty * price
        dust_limit = min_notional if min_notional > 0 else 1.0
        if price > 0 and notional >= dust_limit * 0.98:
            return False

        self.log.warning(
            f"[DUST] Residual below minNotional cannot be closed with an order | "
            f"{direction} qty={real_qty} notional≈${notional:.4f} "
            f"< minNotional=${dust_limit:.2f} — leaving it; the next entry nets it"
        )
        return False

    async def close_position_market(self, direction: str, mode: Optional[str] = None) -> bool:
        """Закрывает позицию рыночным ордером (reduceOnly).

        Если биржа отклоняет reduceOnly с -2022 при живой позиции (рассинхрон
        testnet: «фантомные» bidNotional/askNotional), закрываем обычным MARKET
        ровно на объём позиции и проверяем, что не перевернули её.
        """
        if mode is None:
            mode = self.cfg.mode
        if mode != "live" or not self.client:
            return False
        try:
            real_qty = await self._get_real_position_qty(direction)
            if real_qty <= 0.000001:
                return False
            await self.cancel_all_tp_sl(direction)
            await asyncio.sleep(1.0)
            side = SIDE_SELL if direction == "LONG" else SIDE_BUY
            step_size = self._step_size if self._step_size else 0.001
            qty = _round_step(real_qty, step_size)
            try:
                await self.client.futures_create_order(
                    symbol=self.cfg.symbol,
                    side=side,
                    type=ORDER_TYPE_MARKET,
                    quantity=qty,
                    reduceOnly=True,
                )
            except BinanceAPIException as e:
                if getattr(e, "code", None) != -2022:
                    raise
                self.log.warning(
                    f"[LIVE] reduceOnly close rejected (-2022) | {direction} "
                    f"qty={qty} — falling back to plain MARKET"
                )
                self._invalidate_position_cache()
                real_now = await self._get_real_position_qty(direction)
                if real_now <= 0.000001:
                    return False
                qty = _round_step(real_now, step_size)
                await self.client.futures_create_order(
                    symbol=self.cfg.symbol,
                    side=side,
                    type=ORDER_TYPE_MARKET,
                    quantity=qty,
                )
                # Обычный MARKET не защищён reduceOnly: если позицию успели
                # закрыть между чтением и отправкой, мы открыли встречную ногу.
                self._invalidate_position_cache()
                opposite = "SHORT" if direction == "LONG" else "LONG"
                flipped = await self._get_real_position_qty(opposite)
                if flipped > 0.000001:
                    self.log.error(
                        f"[LIVE] plain MARKET close flipped position | "
                        f"{direction} -> {opposite} qty={flipped} — closing the "
                        f"accidental leg"
                    )
                    await self.client.futures_create_order(
                        symbol=self.cfg.symbol,
                        side=SIDE_BUY if side == SIDE_SELL else SIDE_SELL,
                        type=ORDER_TYPE_MARKET,
                        quantity=_round_step(flipped, step_size),
                    )
                    self._invalidate_position_cache()
            _audit("close_market", symbol=self.cfg.symbol, direction=direction, qty=qty)
            # Закрытие изменило позицию/баланс — кэши невалидны.
            self._invalidate_caches()
            self.log.info(f"[LIVE] Force closed | {direction} qty={qty}")
            return True
        except Exception as e:
            self.log.warning(f"[LIVE] Force close failed: {e}")
            return False

    async def move_sl_to_breakeven(
        self, direction: str, entry_price: float,
        remaining_qty: float = 0.0, tp2_price: float = 0.0, mode: Optional[str] = None
    ) -> None:
        if mode is None:
            mode = self.cfg.mode
        if mode == "live":
            try:
                await self.client.futures_cancel_all_open_orders(symbol=self.cfg.symbol)
                self.log.info(f"[LIVE] All orders cancelled before SL move")
                await asyncio.sleep(1.0)
            except Exception as e:
                self.log.warning(f"[LIVE] Could not cancel orders: {e}")

            for attempt in range(3):
                try:
                    qty = remaining_qty if remaining_qty > 0 else 0.0
                    await self._place_sl(direction, entry_price, qty=qty)
                    self.log.info(f"[LIVE] SL moved to breakeven | stopPrice={entry_price}")
                    break
                except Exception as e:
                    if attempt < 2:
                        self.log.warning(
                            f"[LIVE] SL place attempt {attempt+1} failed: {e} — retrying in 1.5s"
                        )
                        await asyncio.sleep(1.5)
                    else:
                        self.log.error(f"[LIVE] Failed to place SL after 3 attempts: {e}")
                        return

            if tp2_price > 0 and remaining_qty > 0:
                try:
                    qty = await self._adjust_qty(remaining_qty)
                    await self._place_tp_limit(direction, tp2_price, qty)
                    self.log.info(f"[LIVE] TP2 re-placed after SL move | price={tp2_price} qty={qty}")
                except Exception as e:
                    self.log.error(f"[LIVE] Failed to re-place TP2: {e}")
        else:
            self.log.info(f"[PAPER] Would move SL to breakeven | price={entry_price}")

    async def _get_symbol_max_leverage(self) -> Optional[int]:
        """Максимально допустимое плечо символа из futures_leverage_bracket.

        Кэшируется на инстансе после первого успешного чтения. Бросает только
        ошибки самого REST-вызова — их обрабатывает _set_leverage.
        """
        if self._max_leverage_cache is not None:
            return self._max_leverage_cache
        data = await self.client.futures_leverage_bracket(symbol=self.cfg.symbol)
        max_lev = _extract_max_leverage(data)
        if max_lev is not None:
            self._max_leverage_cache = max_lev
        return max_lev

    async def _get_equity(self) -> float:
        """Equity счёта с учётом нереализованного PnL (totalMarginBalance)."""
        now = time.time()
        cache = self._equity_cache
        if cache["value"] is not None and (now - cache["ts"]) < 30.0:
            return float(cache["value"])
        try:
            acct = await self.client.futures_account()
            eq = float(acct.get("totalMarginBalance") or 0.0)
            if eq <= 0:
                eq = float(acct.get("totalWalletBalance") or 0.0) + float(acct.get("totalUnrealizedProfit") or 0.0)
            if eq > 0:
                cache.update(value=eq, ts=now)
                return eq
        except Exception as e:
            self.log.debug(f"[CAP] equity fetch failed: {e}")
        return float(cache["value"] or 0.0)

    def _log_leverage_clamp(self, configured: int, effective: int) -> None:
        """Логирует зажим плеча на старте и при каждом изменении, но не каждый вход."""
        if effective >= configured:
            return
        if self._last_leverage_log == (configured, effective):
            return
        self._last_leverage_log = (configured, effective)
        self.log.info(f"[LEVERAGE] clamped {configured} → {effective} (symbol max)")

    async def _set_leverage(self) -> None:
        """Применяет плечо, зажимая его по биржевому максимуму символа.

        Никогда не бросает наружу: любые ошибки (в т.ч. -4028) только
        логируются, чтобы не срывать открытие позиции вызывающим кодом.
        """
        symbol = getattr(self.cfg, "symbol", None)
        if not symbol or self.client is None:
            self.log.warning("[LEVERAGE] symbol/client unavailable — skipping leverage change")
            return
        try:
            configured = int(self.cfg.leverage)
        except (TypeError, ValueError):
            self.log.warning(
                f"[LEVERAGE] invalid configured leverage={self.cfg.leverage!r} — skipping"
            )
            return
        if configured < 1:
            self.log.warning(
                f"[LEVERAGE] invalid configured leverage={configured} (<1) — skipping"
            )
            return

        max_allowed: Optional[int] = None
        try:
            max_allowed = await self._get_symbol_max_leverage()
        except Exception as e:
            self.log.warning(f"[LEVERAGE] bracket read failed for {symbol}: {e}")

        effective = configured
        if max_allowed is not None and max_allowed >= 1:
            effective = min(configured, max_allowed)

        try:
            await self.client.futures_change_leverage(symbol=symbol, leverage=effective)
            self._log_leverage_clamp(configured, effective)
            return
        except BinanceAPIException as e:
            if getattr(e, "code", None) != -4028:
                self.log.warning(
                    f"[LEVERAGE] could not set {effective}x for {symbol}: {e}"
                )
                return
            # -4028: значение не помещается в bracket-лимиты. Один retry с
            # распарсенным максимумом, иначе с безопасным fallback 20x.
            fallback = max_allowed if (max_allowed is not None and max_allowed >= 1) else 20
            if fallback == effective:
                self.log.warning(
                    f"[LEVERAGE] -4028 for {effective}x on {symbol}; symbol max "
                    f"unknown or unchanged — retry skipped"
                )
                return
            self.log.warning(
                f"[LEVERAGE] -4028 for {effective}x on {symbol} — "
                f"falling back to {fallback}x"
            )
            try:
                await self.client.futures_change_leverage(symbol=symbol, leverage=fallback)
                self._log_leverage_clamp(configured, fallback)
            except Exception as e2:
                self.log.warning(
                    f"[LEVERAGE] fallback to {fallback}x failed for {symbol}: {e2}"
                )
        except Exception as e:
            self.log.warning(f"[LEVERAGE] could not set {effective}x for {symbol}: {e}")

    async def get_realized_pnl(
        self, symbol: str, entry_time_ms: int, exit_time_ms: int,
    ) -> Optional[float]:
        """
        Gets real PnL from Binance for a trade period.
        Uses Income API first (most reliable, includes fees).
        Falls back to userTrades calculation for older trades
        (income API only retains ~7 days).

        Returns None if neither source provides data.
        """
        # Net PnL = realized PnL minus open/close commissions minus funding.
        # This matches Binance position history (net realized PnL), unlike the
        # gross REALIZED_PNL income line which ignores fees.
        try:
            g = {}
            for itype in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"):
                income = await asyncio.wait_for(
                    self.client.futures_income_history(
                        symbol=symbol,
                        incomeType=itype,
                        startTime=entry_time_ms,
                        endTime=exit_time_ms + 60000,
                        limit=50,
                    ),
                    timeout=30,
                )
                if income:
                    g[itype] = sum(float(i.get("income", "0") or 0) for i in income)
                else:
                    g[itype] = 0.0
            # If we have at least the realized PnL, compute net.
            if "REALIZED_PNL" in g and abs(g["REALIZED_PNL"]) > 0.0001:
                # Binance income values: REALIZED_PNL is gross; COMMISSION and
                # FUNDING_FEE are typically NEGATIVE (amounts deducted).
                # So subtract them from gross by ADDING them:
                #   net = gross + commission + funding  (both <= 0)
                total_pnl = g["REALIZED_PNL"] + g["COMMISSION"] + g["FUNDING_FEE"]
                return total_pnl if abs(total_pnl) > 0.0001 else 0.0
        except asyncio.TimeoutError:
            self.log.warning(f"[LIVE] Income API timeout for {symbol}")
        except Exception as e:
            self.log.warning(f"[LIVE] Income API error: {e}")

        # Fallback: parse userTrades for older trades (no income history)
        try:
            trades = await asyncio.wait_for(
                self.client.futures_account_trades(
                    symbol=symbol,
                    startTime=entry_time_ms,
                    endTime=exit_time_ms + 60000,
                ),
                timeout=30,
            )
            if not trades:
                return None
            total_pnl = 0.0
            entry_commission = 0.0
            position_side = None
            for t in trades:
                realized = float(t.get("realizedPnl", "0") or 0)
                commission = float(t.get("commission", "0") or 0)
                commission_asset = t.get("commissionAsset", "")
                commission_usd = commission if commission_asset == "USDT" else 0.0
                side = t.get("side", "")
                if position_side is None:
                    position_side = "LONG" if side == "BUY" else "SHORT"
                    entry_commission += commission_usd
                elif (position_side == "LONG" and side == "SELL") or \
                     (position_side == "SHORT" and side == "BUY"):
                    total_pnl += realized - commission_usd
                    position_side = None
                else:
                    entry_commission += commission_usd
            total_pnl -= entry_commission
            return total_pnl if abs(total_pnl) > 0.0001 else None
        except asyncio.TimeoutError:
            self.log.warning(f"[LIVE] userTrades timeout for {symbol}")
            return None
        except Exception as e:
            self.log.warning(f"[LIVE] userTrades fallback error: {e}")
            return None
