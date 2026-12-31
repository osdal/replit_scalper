"""Асинхронный клиент публичных данных Binance USDⓈ-M Futures для trend-сервиса.

Только публичные эндпоинты (без API-ключей и без торговых операций):
  REST: /fapi/v1/klines, /fapi/v1/premiumIndex, /fapi/v1/fundingRate,
        /futures/data/{openInterestHist,globalLongShortAccountRatio,
                       topLongShortAccountRatio,takerlongshortRatio}
  WS:   combined streams <symbol>@kline_4h|1h|15m

Запросы проходят через общий с ботами AccountGate (bot/binance_gate.py,
файлы bot/data/binance_gate_<env>.json.*), собственный мягкий лимитер
(max_weight_per_min из конфига) и жёсткий порог общего веса (hard_weight_limit).
-1003/429 — уважаем бан (пишем в общий gate, ждём без долбёжки);
-4400 — локальный exponential backoff, без глобального бана;
остальные ошибки — ограниченные повторы с backoff.

Модуль не требует aiohttp/websockets на этапе импорта (их наличие нужно только
для реальных сетевых вызовов), чтобы unit-тесты ядра работали на stdlib.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import re
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .indicators import Candle

log = logging.getLogger("trend.binance")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_BAN_RE = re.compile(r"banned until\s+(\d+)", re.IGNORECASE)


def _now_ms() -> int:
    return int(time.time() * 1000)


class BinanceError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, status: int | None = None,
                 ban_until_ms: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.ban_until_ms = ban_until_ms


class BinanceRateLimit(BinanceError):
    """-1003/-429/418: запрос не выполнен, нужно ждать снятия бана."""


def klines_weight(limit: int) -> int:
    """Вес /fapi/v1/klines по limit (как в bot/binance_gate.py)."""
    if limit >= 1000:
        return 10
    if limit >= 500:
        return 5
    if limit >= 100:
        return 2
    return 1


def parse_ban_until(message: str) -> Optional[int]:
    m = _BAN_RE.search(message or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


class TrendRateLimiter:
    """Скользящее окно 60с: суммарный вес собственных запросов <= max_weight."""

    def __init__(self, max_weight_per_min: int) -> None:
        self.max_weight = max(1, int(max_weight_per_min))
        self._events: deque[tuple[float, int]] = deque()
        self._used = 0
        self._lock = asyncio.Lock()

    def _prune(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= 60.0:
            _, w = self._events.popleft()
            self._used -= w

    def used_weight(self) -> int:
        self._prune(time.monotonic())
        return self._used

    async def acquire(self, weight: int) -> None:
        weight = max(1, int(weight))
        async with self._lock:
            while True:
                now = time.monotonic()
                self._prune(now)
                if not self._events or self._used + weight <= self.max_weight:
                    self._events.append((now, weight))
                    self._used += weight
                    return
                wait = 60.0 - (now - self._events[0][0]) + 0.02
                await asyncio.sleep(max(0.05, min(wait, 1.0)))


class _FallbackGate:
    """Минимальная совместимая замена AccountGate, если bot/binance_gate.py
    недоступен (например, вне контейнера с python-binance). Формат файлов тот же:
    <path>.<pid> с полями ban_until_ms/used_weight_1m/ts/local_weight_1m."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.weight_limit_1m = int(os.getenv("BINANCE_WEIGHT_LIMIT_1M", "2400"))
        self.shed_at = float(os.getenv("BINANCE_SHED_AT", "0.35"))
        self._local_events: list[tuple[float, int]] = []
        self._last_write = 0.0

    def _my_path(self) -> Path:
        return Path(f"{self.path}.{os.getpid()}")

    def _read_all(self) -> dict[str, Any]:
        best = {"ban_until_ms": 0, "used_weight_1m": 0, "ts": 0.0}
        now = time.time()
        for fpath in self.path.parent.glob(self.path.name + "*") if self.path.parent.exists() else []:
            try:
                d = json.loads(Path(fpath).read_text(encoding="utf-8"))
                ban = int(d.get("ban_until_ms", 0) or 0)
                if ban > best["ban_until_ms"] and ban <= _now_ms() + 24 * 3600 * 1000:
                    best["ban_until_ms"] = ban
                if now - float(d.get("ts", 0) or 0) <= 60.0 and float(d.get("ts", 0) or 0) > best["ts"]:
                    best["used_weight_1m"] = int(d.get("used_weight_1m", 0) or 0)
                    best["ts"] = float(d.get("ts", 0) or 0)
            except Exception:
                continue
        return best

    def is_banned(self) -> bool:
        return self._read_all()["ban_until_ms"] > _now_ms()

    def check_and_reserve(self, weight: int = 1, is_critical: bool = False) -> tuple[bool, str]:
        data = self._read_all()
        ban_until = int(data.get("ban_until_ms", 0) or 0)
        if ban_until > _now_ms():
            return False, f"banned until {ban_until} ({(ban_until - _now_ms()) / 1000.0:.0f}s left)"
        return True, "ok"

    def get_status(self) -> dict[str, Any]:
        data = self._read_all()
        return {
            "ban_until_ms": data.get("ban_until_ms", 0),
            "used_weight_1m": data.get("used_weight_1m", 0),
            "weight_limit_1m": self.weight_limit_1m,
            "shed_at": self.shed_at,
            "ts": data.get("ts", 0.0),
        }

    def note_request(self, method: str, uri: str, weight: int, is_critical: bool, allowed: bool) -> None:
        if allowed:
            self._local_events.append((time.monotonic(), int(weight)))
            cutoff = time.monotonic() - 60.0
            self._local_events = [(ts, w) for ts, w in self._local_events if ts >= cutoff]

    def _write(self, data: dict[str, Any], force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_write < 1.0:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(f"{self._my_path()}.tmp.{os.getpid()}.{int(now * 1e6)}")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self._my_path())
            self._last_write = now
        except Exception:
            pass

    def record_response(self, weight_used: int, ban_until_ms: Optional[int] = None) -> None:
        local = sum(w for ts, w in self._local_events if time.monotonic() - ts <= 60.0)
        self._write({
            "ban_until_ms": int(ban_until_ms or 0),
            "used_weight_1m": int(weight_used),
            "ts": time.time(),
            "local_weight_1m": int(local),
        })

    def record_ban(self, ban_until_ms: int) -> None:
        local = sum(w for ts, w in self._local_events if time.monotonic() - ts <= 60.0)
        self._write({
            "ban_until_ms": int(ban_until_ms),
            "used_weight_1m": 0,
            "ts": time.time(),
            "local_weight_1m": int(local),
        }, force=True)


def _load_shared_gate(path: Path):
    """Пытается использовать общий AccountGate ботов (fail-open к fallback)."""
    try:
        bot_dir = str(PROJECT_ROOT / "bot")
        if bot_dir not in sys.path:
            sys.path.insert(0, bot_dir)
        from binance_gate import AccountGate  # type: ignore
        return AccountGate(path=path)
    except Exception as e:
        log.warning("[trend] AccountGate недоступен (%s) — используется локальный gate", e)
        return _FallbackGate(path)


class BinanceClient:
    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        env: str,
        gate_file: str | Path | None = None,
        session: Any | None = None,
    ) -> None:
        ex = cfg["exchange"]
        self.cfg = cfg
        self.base = str(ex.get("fapi_base", "https://fapi.binance.com")).rstrip("/")
        self.timeout = float(ex.get("request_timeout_sec", 15.0))
        self.stagger = float(ex.get("request_stagger_sec", 0.05) or 0.0)
        self.retry_attempts = max(1, int(ex.get("retry_attempts", 3)))
        self.retry_backoff = max(0.1, float(ex.get("retry_backoff_sec", 2.0)))
        self.ban_wait_max = max(1.0, float(ex.get("ban_wait_max_sec", 300.0)))
        self.concurrency = max(1, int(ex.get("concurrency", 4)))
        self.limiter = TrendRateLimiter(int(ex.get("max_weight_per_min", 600)))
        self.hard_weight_limit = int(ex.get("hard_weight_limit", 1500))
        gate_path = Path(gate_file) if gate_file else PROJECT_ROOT / "bot" / "data" / f"binance_gate_{env}.json"
        self.gate_path = gate_path
        self.gate = _load_shared_gate(gate_path)
        self._sem = asyncio.Semaphore(self.concurrency)
        self._session = session
        self._owns_session = session is None
        self._last_request_at = 0.0
        self.stats: dict[str, Any] = {
            "requests": 0,
            "retries": 0,
            "rate_limit_errors": 0,
            "quote_rule_4400": 0,
            "bans_recorded": 0,
            "last_error": None,
            "last_ban_until_ms": 0,
        }

    async def start(self) -> None:
        if self._session is not None:
            return
        import aiohttp  # локальный импорт: ядро/тесты не требуют aiohttp
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self._owns_session = True

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            await self._session.close()
        self._session = None

    # ------------------------------------------------------------------ #
    #  Gate / weight helpers                                             #
    # ------------------------------------------------------------------ #
    def _gate_banned_until(self) -> int:
        try:
            return int((self.gate.get_status() or {}).get("ban_until_ms", 0) or 0)
        except Exception:
            return 0

    def _shared_used_weight(self) -> int:
        try:
            return int((self.gate.get_status() or {}).get("used_weight_1m", 0) or 0)
        except Exception:
            return 0

    async def _wait_gate_ready(self, method: str, path: str, weight: int) -> None:
        """Ждёт снятия бана/снижения общего веса. Не отправляет запрос, пока
        gate явно не разрешит. Слишком долгий бан (>) — исключение, без долбёжки."""
        started = time.monotonic()
        while True:
            allowed, reason = self.gate.check_and_reserve(weight, is_critical=True)
            try:
                self.gate.note_request(method, path, weight, True, allowed)
            except Exception:
                pass
            if not allowed:
                ban_until = self._gate_banned_until()
                msg = str(reason or "")
                m = _BAN_RE.search(msg)
                if m:
                    try:
                        ban_until = max(ban_until, int(m.group(1)))
                    except ValueError:
                        pass
                now_ms = _now_ms()
                remaining = max(0.0, (ban_until - now_ms) / 1000.0) if ban_until else 0.0
                if not remaining:
                    # post-ban resume / неизвестная причина: короткий сон
                    remaining = 1.0
                if time.monotonic() - started + remaining > self.ban_wait_max:
                    raise BinanceRateLimit(
                        f"gate blocked: {reason}", code=-1003 if ban_until else -429,
                        ban_until_ms=ban_until or None,
                    )
                log.warning("[trend] gate blocked (%s) — wait %.1fs", reason, min(remaining + 0.25, 5.0))
                await asyncio.sleep(min(remaining + 0.25, 5.0))
                continue
            used = self._shared_used_weight()
            if used >= self.hard_weight_limit:
                if time.monotonic() - started > 60.0:
                    raise BinanceRateLimit(
                        f"shared weight {used} >= hard limit {self.hard_weight_limit}", code=-429
                    )
                await asyncio.sleep(2.0 + random.random())
                continue
            break

    def _record_response_headers(self, status_code: int, headers: Any, weight: int) -> None:
        try:
            hw = None
            if headers is not None:
                hw = headers.get("X-MBX-USED-WEIGHT-1M") or headers.get("x-mbx-used-weight-1m")
            if hw is not None:
                self.gate.record_response(int(hw))
            elif status_code == 200:
                # На публичных эндпоинтах заголовок обычно есть; если нет — не
                # портим общий header-вес, но локальный gate продолжает жить.
                pass
        except Exception:
            pass

    def _record_ban(self, ban_until_ms: int) -> None:
        try:
            self.gate.record_ban(int(ban_until_ms))
            self.stats["bans_recorded"] += 1
            self.stats["last_ban_until_ms"] = int(ban_until_ms)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    #  Low-level request                                                 #
    # ------------------------------------------------------------------ #
    async def _raw_once(self, method: str, path: str, params: dict[str, Any] | None, weight: int):
        if self._session is None:
            await self.start()
        await self._wait_gate_ready(method, path, weight)
        await self.limiter.acquire(weight)
        async with self._sem:
            # Разносим запросы, чтобы даже при concurrency=4 не было залпа.
            if self.stagger > 0:
                now = time.monotonic()
                wait = self._last_request_at + self.stagger - now
                if wait > 0:
                    await asyncio.sleep(min(wait, 1.0))
                self._last_request_at = time.monotonic()
            self.stats["requests"] += 1
            url = self.base + path
            try:
                async with self._session.request(method, url, params=params or None) as resp:
                    text = await resp.text()
                    status = resp.status
                    headers = resp.headers
                    self._record_response_headers(status, headers, weight)
                    try:
                        data = json.loads(text) if text else None
                    except Exception:
                        data = None
                    if status == 200 and not (isinstance(data, dict) and data.get("code", 0) not in (0, None)):
                        return data
                    code = None
                    msg = text[:500]
                    if isinstance(data, dict):
                        try:
                            code = int(data.get("code")) if data.get("code") is not None else None
                        except (TypeError, ValueError):
                            code = None
                        msg = str(data.get("msg") or msg)
                    if status in (418, 429) or code in (-1003, -429):
                        ban_until = parse_ban_until(msg)
                        if ban_until is None:
                            ra = headers.get("Retry-After") or headers.get("retry-after")
                            if ra:
                                try:
                                    ban_until = _now_ms() + int(float(ra) * 1000)
                                except ValueError:
                                    ban_until = None
                        if ban_until is None:
                            # 429 — короткая пауза; -1003 без времени — fallback
                            fallback = 30.0 if code == -1003 else max(10.0, self.retry_backoff)
                            ban_until = _now_ms() + int(fallback * 1000)
                        self._record_ban(ban_until)
                        self.stats["rate_limit_errors"] += 1
                        self.stats["last_error"] = f"{status}/{code}: {msg}"
                        raise BinanceRateLimit(
                            f"rate limited {status}/{code}: {msg}",
                            code=code or (-1003 if status == 418 else -429),
                            status=status, ban_until_ms=ban_until,
                        )
                    raise BinanceError(
                        f"HTTP {status} code={code}: {msg}", code=code, status=status
                    )
            except BinanceError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.stats["last_error"] = f"{type(e).__name__}: {e}"
                raise BinanceError(f"network error: {type(e).__name__}: {e}") from e

    async def request(self, path: str, params: dict[str, Any] | None = None, *, weight: int = 1) -> Any:
        attempts = self.retry_attempts
        attempt = 0
        last_exc: Exception | None = None
        while attempt < attempts:
            try:
                return await self._raw_once("GET", path, params, weight)
            except BinanceRateLimit as e:
                last_exc = e
                self.stats["retries"] += 1
                ban_until = int(e.ban_until_ms or 0)
                remaining = max(0.0, (ban_until - _now_ms()) / 1000.0) if ban_until else 0.0
                # Один уважительный повтор после снятия бана, если ждать недолго.
                if attempt + 1 < attempts and remaining <= self.ban_wait_max:
                    wait = remaining + 0.5 if remaining > 0 else min(10.0, self.retry_backoff * (2 ** attempt))
                    log.warning("[trend] %s %s rate-limit, retry in %.1fs", path, params.get("symbol") if params else "", wait)
                    await asyncio.sleep(min(wait, self.ban_wait_max))
                    attempt += 1
                    continue
                raise
            except BinanceError as e:
                last_exc = e
                if e.code == -4400:
                    self.stats["quote_rule_4400"] += 1
                    attempt += 1
                    if attempt < attempts:
                        wait = min(60.0, self.retry_backoff * (2 ** (attempt - 1))) + random.random() * 0.5
                        log.warning("[trend] -4400 on %s %s, backoff %.1fs", path,
                                    params.get("symbol") if params else "", wait)
                        await asyncio.sleep(wait)
                        continue
                    raise
                # Постоянные ошибки (например, -1121 invalid symbol) не ретраим.
                if e.code is not None and e.status is not None and 400 <= (e.status or 0) < 500:
                    raise
                attempt += 1
                if attempt < attempts:
                    wait = min(30.0, self.retry_backoff * (2 ** (attempt - 1))) + random.random() * 0.5
                    log.warning("[trend] request failed %s %s: %s — retry in %.1fs",
                                path, params.get("symbol") if params else "", e, wait)
                    await asyncio.sleep(wait)
                    continue
                raise
        if last_exc:
            raise last_exc
        raise BinanceError("request failed")

    # ------------------------------------------------------------------ #
    #  Endpoint helpers                                                  #
    # ------------------------------------------------------------------ #
    async def fetch_klines(self, symbol: str, interval: str, limit: int = 300) -> list[Candle]:
        data = await self.request(
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": interval, "limit": int(limit)},
            weight=klines_weight(int(limit)),
        )
        if not isinstance(data, list):
            raise BinanceError(f"klines {symbol} {interval}: unexpected response")
        return [Candle.from_rest(row) for row in data]

    async def fetch_open_interest_hist(self, symbol: str, period: str, limit: int = 30) -> list[dict[str, Any]]:
        data = await self.request(
            "/futures/data/openInterestHist",
            {"symbol": symbol, "period": period, "limit": int(limit)},
            weight=1,
        )
        return data if isinstance(data, list) else []

    async def fetch_global_long_short(self, symbol: str, period: str, limit: int = 30) -> list[dict[str, Any]]:
        data = await self.request(
            "/futures/data/globalLongShortAccountRatio",
            {"symbol": symbol, "period": period, "limit": int(limit)},
            weight=1,
        )
        return data if isinstance(data, list) else []

    async def fetch_top_long_short(self, symbol: str, period: str, limit: int = 30) -> list[dict[str, Any]]:
        data = await self.request(
            "/futures/data/topLongShortAccountRatio",
            {"symbol": symbol, "period": period, "limit": int(limit)},
            weight=1,
        )
        return data if isinstance(data, list) else []

    async def fetch_taker_ratio(self, symbol: str, period: str, limit: int = 30) -> list[dict[str, Any]]:
        data = await self.request(
            "/futures/data/takerlongshortRatio",
            {"symbol": symbol, "period": period, "limit": int(limit)},
            weight=1,
        )
        return data if isinstance(data, list) else []

    async def fetch_premium_index_all(self) -> dict[str, dict[str, Any]]:
        data = await self.request("/fapi/v1/premiumIndex", {}, weight=10)
        out: dict[str, dict[str, Any]] = {}
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("symbol"):
                    out[str(item["symbol"]).upper()] = item
        elif isinstance(data, dict) and data.get("symbol"):
            out[str(data["symbol"]).upper()] = data
        return out

    async def fetch_premium_index(self, symbol: str) -> dict[str, Any]:
        data = await self.request("/fapi/v1/premiumIndex", {"symbol": symbol}, weight=1)
        return data if isinstance(data, dict) else {}

    async def fetch_funding_history(self, symbol: str, limit: int = 30) -> list[dict[str, Any]]:
        data = await self.request(
            "/fapi/v1/fundingRate",
            {"symbol": symbol, "limit": int(limit)},
            weight=1,
        )
        return data if isinstance(data, list) else []


# --------------------------------------------------------------------------- #
#  WebSocket manager: combined streams, reconnect, dynamic universe           #
# --------------------------------------------------------------------------- #
KlineCallback = Callable[[str, str, Candle, bool], None]


class WSManager:
    """Держит WS-соединения kline_4h/1h/15m по вселенной.

    При изменении вселенной приложение вызывает restart(symbols, ...).
    После каждого (пере)подключения вызывается on_connect() — приложение
    запускает REST-ресинк последних закрытых свечей, чтобы закрыть пропуски.
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        ex = cfg["exchange"]
        self.ws_base = str(ex.get("ws_base", "wss://fstream.binance.com/ws")).rstrip("/")
        self.max_streams = max(1, int(ex.get("max_streams_per_ws", 900)))
        self.min_backoff = max(0.5, float(ex.get("ws_reconnect_min_sec", 1.0)))
        self.max_backoff = max(self.min_backoff, float(ex.get("ws_reconnect_max_sec", 30.0)))
        self._gen = 0
        self._tasks: list[asyncio.Task] = []
        self._symbols: set[str] = set()
        self._connected_workers = 0
        self._on_connect: Callable[[], Any] | None = None
        self.reconnects = 0
        self.msgs = 0
        self.last_msg_ts = 0.0
        self.last_error: str | None = None

    @property
    def connected(self) -> bool:
        return self._connected_workers > 0

    def _combined_url(self, streams: list[str]) -> str:
        joined = "/".join(streams)
        if self.ws_base.endswith("/ws"):
            base = self.ws_base[:-3] + "/stream"
        elif self.ws_base.endswith("/stream"):
            base = self.ws_base
        else:
            base = self.ws_base + "/stream"
        return f"{base}?streams={joined}"

    def _handle_raw(self, raw: str | bytes, on_kline: KlineCallback) -> None:
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "ignore")
            obj = json.loads(raw)
            payload = obj.get("data", obj) if isinstance(obj, dict) else None
            if not isinstance(payload, dict) or payload.get("e") != "kline":
                return
            k = payload.get("k") or {}
            symbol = str(payload.get("s") or k.get("s") or "").upper()
            interval = str(k.get("i") or "")
            if not symbol or interval not in ("4h", "1h", "15m"):
                return
            candle = Candle.from_ws(k)
            self.msgs += 1
            self.last_msg_ts = time.time()
            on_kline(symbol, interval, candle, bool(k.get("x")))
        except Exception as e:
            self.last_error = f"ws parse: {e}"
            log.debug("[trend] ws message ignored: %s", e)

    async def restart(
        self,
        symbols: list[str],
        on_kline: KlineCallback,
        on_connect: Callable[[], Any] | None = None,
    ) -> None:
        new_set = set(symbols)
        self._symbols = new_set
        self._on_connect = on_connect
        await self._cancel_tasks()
        streams = [
            f"{sym.lower()}@kline_{tf}"
            for sym in sorted(new_set)
            for tf in ("4h", "1h", "15m")
        ]
        self._gen += 1
        gen = self._gen
        chunks = [streams[i:i + self.max_streams] for i in range(0, len(streams), self.max_streams)]
        for chunk in chunks:
            self._tasks.append(asyncio.create_task(self._worker(gen, chunk, on_kline)))

    async def _cancel_tasks(self) -> None:
        tasks = self._tasks
        self._tasks = []
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._connected_workers = 0

    async def stop(self) -> None:
        self._gen += 1
        await self._cancel_tasks()

    async def _worker(self, gen: int, streams: list[str], on_kline: KlineCallback) -> None:
        import websockets  # локальный импорт

        url = self._combined_url(streams)
        backoff = self.min_backoff
        first = True
        while gen == self._gen:
            try:
                async with websockets.connect(
                    url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=4_000_000,
                ) as ws:
                    if gen != self._gen:
                        break
                    self._connected_workers += 1
                    if not first:
                        self.reconnects += 1
                    first = False
                    backoff = self.min_backoff
                    self.last_error = None
                    log.info("[trend] WS connected: %d streams", len(streams))
                    if self._on_connect is not None:
                        try:
                            res = self._on_connect()
                            if asyncio.iscoroutine(res):
                                asyncio.create_task(res)
                        except Exception as e:
                            log.warning("[trend] on_connect failed: %s", e)
                    try:
                        async for raw in ws:
                            if gen != self._gen:
                                break
                            self._handle_raw(raw, on_kline)
                    finally:
                        self._connected_workers = max(0, self._connected_workers - 1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("[trend] WS error (%d streams): %s", len(streams), self.last_error)
            if gen != self._gen:
                break
            delay = backoff + random.random() * min(1.0, backoff * 0.25)
            log.info("[trend] WS reconnect in %.1fs", delay)
            await asyncio.sleep(delay)
            backoff = min(self.max_backoff, backoff * 2.0)

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "symbols": len(self._symbols),
            "streams": len(self._symbols) * 3,
            "messages": self.msgs,
            "last_message_age_sec": (time.time() - self.last_msg_ts) if self.last_msg_ts else None,
            "reconnects": self.reconnects,
            "last_error": self.last_error,
        }
