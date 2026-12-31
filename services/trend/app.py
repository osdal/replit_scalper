#!/usr/bin/env python3
"""Trend-сервис: внутридневной тренд/вероятность разворота по символам из bots.

Запуск:
    python3 -m services.trend.app
    python3 -m services.trend.app --once            # один расчёт и выход
    python3 -m services.trend.app --once --symbols BTCUSDT,ETHUSDT  # отладка

Выходы:
    data/trend_<env>.json              — атомарный снимок (JSON по каждому символу)
    logs/trend_decisions_<env>.jsonl   — решения и причины (JSONL, ротация)
    stdout/stderr                      — журнал сервиса

Только публичные данные Binance USDⓈ-M Futures. Read-only по отношению к БД,
ботам и биржам: никаких ордеров и изменений в bots/trades.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import fcntl
import hashlib
import json
import logging
import math
import os
import random
import signal
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .binance_client import BinanceClient, BinanceError, BinanceRateLimit, WSManager
from .config import load_config
from .indicators import Candle
from .scoring import analyze_symbol, public_symbol_json
from .universe import (
    PROJECT_ROOT,
    UniverseTracker,
    decisions_log_path,
    default_db_path,
    env_name,
    gate_path,
    load_universe_from_db,
    lock_path,
    normalize_symbols,
    snapshot_path,
)

log = logging.getLogger("trend.app")

MAX_DECISIONS_LOG_BYTES = 50 * 1024 * 1024


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_from_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _finite_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))


def sanitize_json(obj: Any) -> Any:
    """Заменяет NaN/Infinity на None и несериализуемые объекты на str."""
    if isinstance(obj, dict):
        return {str(k): sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_json(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    return str(obj)


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(sanitize_json(obj), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class FileLock:
    """Защита от второго экземпляра сервиса на тот же env."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError(f"trend service already running (lock: {self.path})")
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass
        self._fh = None


def parse_interval_ms(value: str | int) -> int:
    if isinstance(value, (int, float)):
        return max(1000, int(value) * 1000)
    s = str(value).strip().lower()
    if s.endswith("m"):
        return int(s[:-1]) * 60_000
    if s.endswith("h"):
        return int(s[:-1]) * 3_600_000
    if s.endswith("s"):
        return int(s[:-1]) * 1000
    return int(s) * 60_000


def upsert_closed(closed: list[Candle], candle: Candle, max_keep: int) -> None:
    """Вставляет/обновляет закрытую свечу по open_time, сохраняет порядок и лимит."""
    if not closed:
        closed.append(candle)
    else:
        # Обычный путь — свеча в конец (или обновление последней).
        if candle.open_time > closed[-1].open_time:
            closed.append(candle)
        elif candle.open_time == closed[-1].open_time:
            closed[-1] = candle
        else:
            found = False
            for i in range(len(closed) - 1, -1, -1):
                if closed[i].open_time == candle.open_time:
                    closed[i] = candle
                    found = True
                    break
                if closed[i].open_time < candle.open_time:
                    closed.insert(i + 1, candle)
                    found = True
                    break
            if not found:
                closed.insert(0, candle)
    if len(closed) > max_keep:
        del closed[: len(closed) - max_keep]


class SymbolState:
    def __init__(self, symbol: str, cfg: dict[str, Any]) -> None:
        self.symbol = symbol
        self.cfg = cfg
        self.closed: dict[str, list[Candle]] = {"4h": [], "1h": [], "15m": []}
        self.forming: dict[str, Optional[Candle]] = {"4h": None, "1h": None, "15m": None}
        self.metrics: dict[str, Any] = {
            "oi_1h": [],
            "oi_4h": [],
            "global_1h": [],
            "global_4h": [],
            "top_1h": [],
            "top_4h": [],
            "taker_1h": [],
            "taker_4h": [],
            "premium": {},
            "funding_history": [],
        }
        self.warmed = False
        self.warmed_at_ms = 0
        self.last_warmup_attempt_ms = 0
        self.errors: dict[str, str] = {}
        self.next_1h_ms = 0
        self.next_4h_ms = 0
        self.next_funding_ms = 0
        self.inflight: set[str] = set()

    def set_error(self, key: str, message: str | None) -> None:
        if message:
            self.errors[key] = message
        else:
            self.errors.pop(key, None)


class TrendService:
    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        env: str | None = None,
        db_path: str | Path | None = None,
        gate_file: str | Path | None = None,
        snapshot_file: str | Path | None = None,
        decisions_file: str | Path | None = None,
        lock_file: str | Path | None = None,
        symbols_override: list[str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.env = env_name(env)
        self.db_path = Path(db_path) if db_path else default_db_path(self.env)
        self.gate_file = Path(gate_file) if gate_file else gate_path(self.env)
        self.snapshot_file = Path(snapshot_file) if snapshot_file else snapshot_path(self.env)
        self.decisions_file = Path(decisions_file) if decisions_file else decisions_log_path(self.env)
        self.lock_file = Path(lock_file) if lock_file else lock_path(self.env)
        self.symbols_override = (
            normalize_symbols(symbols_override) if symbols_override else None
        )
        self.client = BinanceClient(cfg, env=self.env, gate_file=self.gate_file)
        self.ws = WSManager(cfg)
        self.tracker = UniverseTracker(self.db_path)
        self.states: dict[str, SymbolState] = {}
        self.analyses: dict[str, dict[str, Any]] = {}
        self.premium_map: dict[str, dict[str, Any]] = {}
        self.warming: set[str] = set()
        self._warmup_tasks: set[asyncio.Task] = set()
        self._metric_tasks: set[asyncio.Task] = set()
        self._background_tasks: list[asyncio.Task] = []
        self._resync_lock = asyncio.Lock()
        self._compute_event = asyncio.Event()
        self.shutdown = asyncio.Event()
        self.status = "warming_up"
        self.initial_warmup_done = False
        self.first_ok_published = False
        self.started_at = iso_from_ms(now_ms())
        self.global_errors: dict[str, str] = {}
        self.universe_error: str | None = None
        self.last_compute_ms = 0
        self.compute_count = 0
        self.last_compute_duration_ms = 0
        self._ws_started_symbols: list[str] = []
        self._lock = FileLock(self.lock_file)

    # ------------------------------------------------------------------ #
    #  Snapshot / decisions                                              #
    # ------------------------------------------------------------------ #
    def _build_snapshot(self, now_ms_value: int) -> dict[str, Any]:
        symbols_public: dict[str, Any] = {}
        for sym in sorted(self.analyses):
            symbols_public[sym] = public_symbol_json(self.analyses[sym])
        universe = (
            list(self.symbols_override)
            if self.symbols_override is not None
            else list(self.tracker.symbols)
        )
        errors: dict[str, Any] = {}
        for sym, st in sorted(self.states.items()):
            if st.errors:
                errors[sym] = dict(st.errors)
        warming = sorted(
            s for s in self.states
            if s not in self.analyses or s in self.warming
        )
        ready_count = len(symbols_public)
        if not self.initial_warmup_done or (ready_count == 0 and not self.first_ok_published):
            status = "warming_up"
        elif ready_count == 0:
            status = "error"
        elif self.universe_error and ready_count < len(universe):
            status = "ok"  # данные по прежним символам валидны, ошибка БД в errors
        else:
            status = "ok"
        return {
            "schema_version": 1,
            "env": self.env,
            "status": status,
            "updated_at": iso_from_ms(now_ms_value),
            "updated_at_ms": now_ms_value,
            "started_at": self.started_at,
            "preliminary_mode": "A",
            "timeframes": {"main": "4h", "early": ["1h", "15m"], "recompute": str(self.cfg["service"].get("recompute_interval", "15m"))},
            "universe": universe,
            "universe_source": str(self.db_path),
            "universe_error": self.universe_error,
            "warming_symbols": warming,
            "errors": errors,
            "global_errors": dict(self.global_errors),
            "auto_mode": dict(self.cfg.get("auto_mode") or {}),
            "config": {
                "auto_mode": dict(self.cfg.get("auto_mode") or {}),
                "snapshot_max_age_sec": int(self.cfg["service"].get("snapshot_max_age_sec", 1800)),
                "min_bars": dict(self.cfg["service"].get("min_bars") or {}),
                "thresholds": dict(self.cfg.get("thresholds") or {}),
            },
            "symbols": symbols_public,
            "stats": {
                "symbols_universe": len(universe),
                "symbols_ready": ready_count,
                "symbols_errors": len(errors),
                "compute_count": self.compute_count,
                "last_compute_ms": self.last_compute_ms,
                "last_compute_duration_ms": self.last_compute_duration_ms,
                "service_weight_1m": self.client.limiter.used_weight(),
                "shared_weight_1m": self._shared_weight(),
                "requests": dict(self.client.stats),
                "ws": self.ws.status(),
                "gate_file": str(self.gate_file),
            },
        }

    def _shared_weight(self) -> int | None:
        try:
            return int((self.client.gate.get_status() or {}).get("used_weight_1m", 0) or 0)
        except Exception:
            return None

    def _write_snapshot(self, now_ms_value: int | None = None, status_override: str | None = None) -> dict[str, Any]:
        now = now_ms_value if now_ms_value is not None else now_ms()
        snap = self._build_snapshot(now)
        if status_override:
            snap["status"] = status_override
        atomic_write_json(self.snapshot_file, snap)
        return snap

    def _append_decisions(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        try:
            self.decisions_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                if self.decisions_file.exists() and self.decisions_file.stat().st_size >= MAX_DECISIONS_LOG_BYTES:
                    backup = self.decisions_file.with_name(self.decisions_file.name + ".1")
                    os.replace(self.decisions_file, backup)
            except Exception:
                pass
            with self.decisions_file.open("a", encoding="utf-8") as f:
                for e in entries:
                    f.write(json.dumps(sanitize_json(e), ensure_ascii=False, allow_nan=False) + "\n")
                f.flush()
        except Exception as e:
            log.warning("[trend] failed to write decisions log %s: %s", self.decisions_file, e)

    async def compute_and_publish(self, reason: str = "schedule") -> dict[str, Any]:
        t0 = time.monotonic()
        now = now_ms()
        entries: list[dict[str, Any]] = []
        symbols = list(self.symbols_override) if self.symbols_override is not None else list(self.tracker.symbols)
        new_analyses: dict[str, dict[str, Any]] = {}
        for sym in sorted(symbols):
            st = self.states.get(sym)
            if st is None or not st.warmed:
                continue
            try:
                analysis = analyze_symbol(
                    sym,
                    now,
                    st.closed,
                    st.forming,
                    st.metrics,
                    self.cfg,
                )
                new_analyses[sym] = analysis
                st.set_error("analysis", None)
                entry = {
                    "time": iso_from_ms(now),
                    "symbol": sym,
                    "decision": {
                        k: v for k, v in public_symbol_json(analysis).items()
                    },
                    "reasons": analysis.get("_reasons"),
                    "early_reasons": analysis.get("_early_reasons"),
                    "errors": dict(st.errors) or None,
                }
                entries.append(entry)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                st.set_error("analysis", msg)
                log.debug("[trend] analyze %s failed: %s", sym, msg)
        self.analyses = new_analyses
        now2 = now_ms()
        # Статистика должна попасть уже в этот снимок, а не в следующий.
        self.last_compute_ms = now2
        self.compute_count += 1
        self.last_compute_duration_ms = int((time.monotonic() - t0) * 1000)
        snap = self._write_snapshot(now2)
        self._append_decisions(entries)
        if snap["status"] == "ok":
            self.first_ok_published = True
            self.status = "ok"
        else:
            self.status = snap["status"]
        trends = collections.Counter(
            (a.get("recommendation"), a.get("trend")) for a in new_analyses.values()
        )
        log.info(
            "[trend] compute (%s): status=%s ready=%d/%d in %dms; %s",
            reason,
            snap["status"],
            len(new_analyses),
            len(symbols),
            self.last_compute_duration_ms,
            ", ".join(f"{r}/{t}={n}" for (r, t), n in sorted(trends.items(), key=lambda kv: -kv[1])[:6]) or "no symbols",
        )
        return snap

    # ------------------------------------------------------------------ #
    #  Warmup / resync / metrics                                         #
    # ------------------------------------------------------------------ #
    def _max_keep(self) -> int:
        return int(self.cfg["service"].get("max_klines_keep", 320))

    def _merge_rest_klines(self, st: SymbolState, interval: str, candles: list[Candle], ts_ms: int) -> None:
        closed = st.closed[interval]
        max_keep = self._max_keep()
        fetched_forming: Optional[Candle] = None
        for c in sorted(candles, key=lambda x: x.open_time):
            if c.close_time > ts_ms:
                if fetched_forming is None or c.open_time >= fetched_forming.open_time:
                    fetched_forming = c
            else:
                upsert_closed(closed, c, max_keep)
        cur_forming = st.forming.get(interval)
        if fetched_forming is not None:
            if cur_forming is None or fetched_forming.open_time > cur_forming.open_time:
                st.forming[interval] = fetched_forming
            elif fetched_forming.open_time == cur_forming.open_time:
                # WS-свеча обычно свежее; не затираем её REST-снимком.
                if not self.ws.connected:
                    st.forming[interval] = fetched_forming
        # Фантомная формирующаяся свеча, которая уже закрылась в REST.
        if cur_forming is not None and closed and closed[-1].open_time >= cur_forming.open_time:
            st.forming[interval] = fetched_forming if (fetched_forming and fetched_forming.open_time > closed[-1].open_time) else None

    def _on_ws_kline(self, symbol: str, interval: str, candle: Candle, closed: bool) -> None:
        st = self.states.get(symbol)
        if st is None:
            return
        if closed:
            upsert_closed(st.closed[interval], candle, self._max_keep())
            cur = st.forming.get(interval)
            if cur is not None and cur.open_time <= candle.open_time:
                st.forming[interval] = None
        else:
            cur = st.forming.get(interval)
            if cur is None or candle.open_time >= cur.open_time:
                st.forming[interval] = candle

    async def _fetch_klines_set(self, client: BinanceClient, symbol: str, limit: int) -> dict[str, list[Candle]]:
        res = await asyncio.gather(
            client.fetch_klines(symbol, "4h", limit),
            client.fetch_klines(symbol, "1h", limit),
            client.fetch_klines(symbol, "15m", limit),
            return_exceptions=True,
        )
        out: dict[str, list[Candle]] = {}
        errors: list[str] = []
        for tf, r in zip(("4h", "1h", "15m"), res):
            if isinstance(r, BaseException):
                errors.append(f"{tf}: {type(r).__name__}: {r}")
            else:
                out[tf] = r
        if errors:
            raise BinanceError("klines failed: " + "; ".join(errors))
        return out

    async def _refresh_metrics_group(self, st: SymbolState, period: str, suffix: str) -> bool:
        limit = int(self.cfg["exchange"].get("metrics_limit", 30))
        sym = st.symbol
        client = self.client
        names = ("oi", "global", "top", "taker")
        coros = (
            client.fetch_open_interest_hist(sym, period, limit),
            client.fetch_global_long_short(sym, period, limit),
            client.fetch_top_long_short(sym, period, limit),
            client.fetch_taker_ratio(sym, period, limit),
        )
        results = await asyncio.gather(*coros, return_exceptions=True)
        ok_all = True
        for name, res in zip(names, results):
            key = f"{name}_{suffix}"
            if isinstance(res, BaseException):
                ok_all = False
                st.set_error(key, f"{type(res).__name__}: {res}")
            else:
                st.metrics[key] = res
                st.set_error(key, None)
        return ok_all

    async def _refresh_funding(self, st: SymbolState) -> bool:
        try:
            hist = await self.client.fetch_funding_history(
                st.symbol, int(self.cfg["exchange"].get("funding_limit", 30))
            )
            st.metrics["funding_history"] = hist
            st.set_error("funding_history", None)
            return True
        except Exception as e:
            st.set_error("funding_history", f"{type(e).__name__}: {e}")
            return False

    def _schedule_next_metrics(self, st: SymbolState, ts_ms: int, *, jitter: bool = True, error: bool = False) -> None:
        svc = self.cfg["service"]
        if error:
            spread1 = 900_000
            spread4 = 900_000
            spreadf = 900_000
        else:
            spread1 = 120_000
            spread4 = 300_000
            spreadf = 300_000
        h = zlib.crc32(st.symbol.encode("utf-8"))
        j1 = (h % 1000) / 1000.0 if jitter else 0.0
        j4 = ((h >> 10) % 1000) / 1000.0 if jitter else 0.0
        jf = ((h >> 20) % 1000) / 1000.0 if jitter else 0.0
        st.next_1h_ms = ts_ms + int(svc.get("metrics_refresh_1h_sec", 900) * 1000) + int(spread1 * j1)
        st.next_4h_ms = ts_ms + int(svc.get("metrics_refresh_4h_sec", 3600) * 1000) + int(spread4 * j4)
        st.next_funding_ms = ts_ms + int(svc.get("funding_refresh_sec", 3600) * 1000) + int(spreadf * jf)

    async def _warmup_one(self, symbol: str) -> None:
        st = self.states.get(symbol)
        if st is None:
            return
        st.last_warmup_attempt_ms = now_ms()
        try:
            klines_limit = int(self.cfg["exchange"].get("klines_limit", 300))
            data = await self._fetch_klines_set(self.client, symbol, klines_limit)
            ts = now_ms()
            for tf, candles in data.items():
                self._merge_rest_klines(st, tf, candles, ts)
            # Метрики: 1h/4h и история фандинга. Ошибки не отменяют прогретый
            # kline-кэш — они попадут в errors и перезапросятся позже (без долбёжки).
            ts = now_ms()
            ok1 = await self._refresh_metrics_group(st, "1h", "1h")
            ok4 = await self._refresh_metrics_group(st, "4h", "4h")
            okf = await self._refresh_funding(st)
            premium = self.premium_map.get(symbol)
            if premium:
                st.metrics["premium"] = premium
                st.set_error("premium", None)
            elif not st.metrics.get("premium"):
                st.set_error("premium", "premiumIndex not received yet")
            st.warmed = True
            st.warmed_at_ms = now_ms()
            st.set_error("warmup", None)
            self._schedule_next_metrics(st, ts, jitter=True, error=not (ok1 and ok4 and okf))
            bars = {tf: len(st.closed[tf]) for tf in ("4h", "1h", "15m")}
            log.info("[trend] warmed %s: bars=%s", symbol, bars)
        except Exception as e:
            st.set_error("warmup", f"{type(e).__name__}: {e}")
            log.warning("[trend] warmup %s failed: %s", symbol, e)
        finally:
            self.warming.discard(symbol)
            self._compute_event.set()

    async def _resync_symbol(self, st: SymbolState) -> None:
        limit = int(self.cfg["exchange"].get("resync_klines_limit", 5))
        try:
            data = await self._fetch_klines_set(self.client, st.symbol, limit)
            ts = now_ms()
            for tf, candles in data.items():
                self._merge_rest_klines(st, tf, candles, ts)
            st.set_error("resync", None)
        except Exception as e:
            st.set_error("resync", f"{type(e).__name__}: {e}")
            log.warning("[trend] resync %s failed: %s", st.symbol, e)

    async def _resync_all(self) -> None:
        if self._resync_lock.locked():
            return
        async with self._resync_lock:
            symbols = [
                s for s in (self.symbols_override or self.tracker.symbols)
                if s in self.states and self.states[s].warmed
            ]
            if not symbols:
                return
            log.info("[trend] resync closed candles after WS connect: %d symbols", len(symbols))
            results = await asyncio.gather(
                *(self._resync_symbol(self.states[s]) for s in symbols),
                return_exceptions=True,
            )
            errs = sum(1 for r in results if isinstance(r, BaseException))
            log.info("[trend] resync done: %d symbols, task errors=%d", len(symbols), errs)

    def _on_ws_connect(self):
        return self._resync_all()

    async def _restart_ws(self) -> None:
        symbols = list(self.symbols_override) if self.symbols_override is not None else list(self.tracker.symbols)
        if symbols == self._ws_started_symbols and self.ws.connected:
            return
        self._ws_started_symbols = list(symbols)
        await self.ws.restart(symbols, self._on_ws_kline, self._on_ws_connect)

    async def _refresh_premium(self) -> bool:
        try:
            data = await self.client.fetch_premium_index_all()
            self.premium_map = data
            ts = now_ms()
            for sym, st in self.states.items():
                item = data.get(sym)
                if item:
                    st.metrics["premium"] = item
                    st.set_error("premium", None)
                else:
                    st.set_error("premium", "symbol missing in premiumIndex")
            self.global_errors.pop("premium_index", None)
            return True
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            self.global_errors["premium_index"] = msg
            log.warning("[trend] premiumIndex refresh failed: %s", msg)
            return False

    async def _refresh_universe(self, *, initial: bool = False) -> None:
        if self.symbols_override is not None:
            symbols = list(self.symbols_override)
            added = [s for s in symbols if s not in self.states]
            removed = [s for s in self.states if s not in set(symbols)]
            self.universe_error = None
        else:
            res = self.tracker.refresh()
            if not res["ok"]:
                self.universe_error = str(res.get("error") or "unknown universe error")
                log.warning("[trend] universe refresh failed: %s", self.universe_error)
                return
            self.universe_error = None
            symbols = list(res["symbols"])  # type: ignore[arg-type]
            added = list(res["added"])  # type: ignore[arg-type]
            removed = list(res["removed"])  # type: ignore[arg-type]
        for sym in removed:
            self.states.pop(sym, None)
            self.analyses.pop(sym, None)
            self.warming.discard(sym)
            log.info("[trend] symbol removed from universe: %s", sym)
        if added:
            log.info("[trend] new symbols in universe: %s", ", ".join(added))
        for sym in added:
            st = SymbolState(sym, self.cfg)
            premium = self.premium_map.get(sym)
            if premium:
                st.metrics["premium"] = premium
            self.states[sym] = st
        if initial:
            return
        if not symbols:
            self.status = "error"
            self._write_snapshot()
            return
        # Тёплый кэш уже есть у прежних символов; новые прогреваем в фоне.
        for sym in added:
            if sym not in self.warming:
                self.warming.add(sym)
                task = asyncio.create_task(self._warmup_one(sym))
                self._warmup_tasks.add(task)
                task.add_done_callback(self._warmup_tasks.discard)
        changed_ws = bool(added or removed)
        if changed_ws:
            await self._restart_ws()
        if added:
            self._compute_event.set()

    # ------------------------------------------------------------------ #
    #  Background loops                                                  #
    # ------------------------------------------------------------------ #
    async def _universe_loop(self) -> None:
        interval = max(5.0, float(self.cfg["service"].get("universe_refresh_sec", 60)))
        while not self.shutdown.is_set():
            try:
                await asyncio.wait_for(self.shutdown.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self._refresh_universe()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("[trend] universe loop error: %s", e)

    async def _premium_loop(self) -> None:
        interval = max(10.0, float(self.cfg["service"].get("premium_refresh_sec", 60)))
        while not self.shutdown.is_set():
            try:
                await asyncio.wait_for(self.shutdown.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self._refresh_premium()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("[trend] premium loop error: %s", e)

    def _spawn_metrics_task(self, st: SymbolState, kind: str) -> None:
        if kind in st.inflight:
            return
        st.inflight.add(kind)
        sym = st.symbol

        async def runner() -> None:
            ok = False
            try:
                cur = self.states.get(sym)
                if cur is None:
                    return
                if kind == "1h":
                    ok = await self._refresh_metrics_group(cur, "1h", "1h")
                elif kind == "4h":
                    ok = await self._refresh_metrics_group(cur, "4h", "4h")
                elif kind == "funding":
                    ok = await self._refresh_funding(cur)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                cur = self.states.get(sym)
                if cur is not None:
                    cur.set_error(kind, f"{type(e).__name__}: {e}")
                log.warning("[trend] metrics %s %s failed: %s", kind, sym, e)
            finally:
                cur = self.states.get(sym)
                if cur is not None:
                    cur.inflight.discard(kind)
                    ts = now_ms()
                    svc = self.cfg["service"]
                    if kind == "1h":
                        spread = 120_000
                        base = int(svc.get("metrics_refresh_1h_sec", 900) * 1000)
                    elif kind == "4h":
                        spread = 300_000
                        base = int(svc.get("metrics_refresh_4h_sec", 3600) * 1000)
                    else:
                        spread = 300_000
                        base = int(svc.get("funding_refresh_sec", 3600) * 1000)
                    if not ok:
                        base = min(base, 900_000)
                        spread = 120_000
                    h = zlib.crc32(f"{sym}:{kind}".encode("utf-8"))
                    due = ts + base + int(spread * ((h % 1000) / 1000.0))
                    if kind == "1h":
                        cur.next_1h_ms = due
                    elif kind == "4h":
                        cur.next_4h_ms = due
                    else:
                        cur.next_funding_ms = due

        task = asyncio.create_task(runner())
        self._metric_tasks.add(task)
        task.add_done_callback(self._metric_tasks.discard)

    async def _metrics_loop(self) -> None:
        while not self.shutdown.is_set():
            ts = now_ms()
            try:
                for st in list(self.states.values()):
                    if not st.warmed:
                        continue
                    if ts >= st.next_1h_ms:
                        self._spawn_metrics_task(st, "1h")
                    if ts >= st.next_4h_ms:
                        self._spawn_metrics_task(st, "4h")
                    if ts >= st.next_funding_ms:
                        self._spawn_metrics_task(st, "funding")
            except Exception as e:
                log.warning("[trend] metrics loop error: %s", e)
            try:
                await asyncio.wait_for(self.shutdown.wait(), timeout=5.0)
                break
            except asyncio.TimeoutError:
                pass

    async def _warmup_retry_loop(self) -> None:
        while not self.shutdown.is_set():
            try:
                await asyncio.wait_for(self.shutdown.wait(), timeout=30.0)
                break
            except asyncio.TimeoutError:
                pass
            ts = now_ms()
            try:
                for sym, st in list(self.states.items()):
                    if st.warmed or sym in self.warming:
                        continue
                    if ts - st.last_warmup_attempt_ms < 60_000:
                        continue
                    self.warming.add(sym)
                    task = asyncio.create_task(self._warmup_one(sym))
                    self._warmup_tasks.add(task)
                    task.add_done_callback(self._warmup_tasks.discard)
            except Exception as e:
                log.warning("[trend] warmup retry loop error: %s", e)

    async def _recompute_loop(self) -> None:
        interval_ms = parse_interval_ms(self.cfg["service"].get("recompute_interval", "15m"))
        delay_sec = float(self.cfg["service"].get("recompute_delay_sec", 2.0))
        while not self.shutdown.is_set():
            now = now_ms()
            next_tick = ((now // interval_ms) + 1) * interval_ms + int(delay_sec * 1000)
            wait_sec = max(0.1, (next_tick - now) / 1000.0)
            reason = "schedule"
            self._compute_event.clear()
            try:
                await asyncio.wait_for(self._compute_event.wait(), timeout=wait_sec)
                reason = "event"
                # Не допускаем слишком частых пересчётов при серии событий.
                await asyncio.sleep(1.0)
            except asyncio.TimeoutError:
                reason = "schedule"
            if self.shutdown.is_set():
                break
            try:
                await self.compute_and_publish(reason)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("[trend] compute loop error: %s", e)

    # ------------------------------------------------------------------ #
    #  Lifecycle                                                         #
    # ------------------------------------------------------------------ #
    async def run(self, *, once: bool = False) -> int:
        self._lock.acquire()
        try:
            await self.client.start()
            await self._refresh_universe(initial=True)
            # Стартовый снимок warming_up: API сразу видит, что сервис ещё не готов.
            self._write_snapshot()
            await self._refresh_premium()
            for st in self.states.values():
                p = self.premium_map.get(st.symbol)
                if p:
                    st.metrics["premium"] = p
            symbols = list(self.symbols_override) if self.symbols_override is not None else list(self.tracker.symbols)
            if not symbols:
                log.error("[trend] universe is empty — waiting for bots (DB: %s)", self.db_path)
                self.initial_warmup_done = True
                self.status = "error"
                self._write_snapshot()
                if once:
                    return 1
                # Не выходим: новые строки в bots должны подхватываться без рестарта.
                self._background_tasks = [
                    asyncio.create_task(self._universe_loop()),
                    asyncio.create_task(self._premium_loop()),
                    asyncio.create_task(self._metrics_loop()),
                    asyncio.create_task(self._warmup_retry_loop()),
                    asyncio.create_task(self._recompute_loop()),
                ]
                return await self._wait_shutdown()
            log.info("[trend] warming up %d symbols from %s (env=%s)", len(symbols), self.db_path, self.env)
            for sym in symbols:
                if sym not in self.warming:
                    self.warming.add(sym)
                    task = asyncio.create_task(self._warmup_one(sym))
                    self._warmup_tasks.add(task)
                    task.add_done_callback(self._warmup_tasks.discard)
            if self._warmup_tasks:
                await asyncio.gather(*list(self._warmup_tasks), return_exceptions=True)
            self.initial_warmup_done = True
            if not once:
                await self._restart_ws()
            log.info("[trend] initial warmup done: warmed=%d/%d", sum(1 for s in symbols if self.states.get(s) and self.states[s].warmed), len(symbols))
            snap = await self.compute_and_publish("warmup")
            if once:
                log.info("[trend] once finished: status=%s ready=%d snapshot=%s", snap["status"], len(snap["symbols"]), self.snapshot_file)
                return 0 if snap["symbols"] else 1
            # Фоновые циклы
            self._background_tasks = [
                asyncio.create_task(self._universe_loop()),
                asyncio.create_task(self._premium_loop()),
                asyncio.create_task(self._metrics_loop()),
                asyncio.create_task(self._warmup_retry_loop()),
                asyncio.create_task(self._recompute_loop()),
            ]
            return await self._wait_shutdown()
        finally:
            try:
                await self.ws.stop()
            except Exception:
                pass
            try:
                await self.client.close()
            except Exception:
                pass
            self._lock.release()

    async def _wait_shutdown(self) -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):
                pass
        await self.shutdown.wait()
        log.info("[trend] shutting down")
        for t in self._background_tasks:
            t.cancel()
        await asyncio.gather(*self._background_tasks, return_exceptions=True)
        pending = list(self._warmup_tasks) + list(self._metric_tasks)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await self.ws.stop()
        # Помечаем снимок остановленным, чтобы API не действовал по старым данным.
        try:
            self._write_snapshot(status_override="stopped")
        except Exception as e:
            log.warning("[trend] failed to write stopped snapshot: %s", e)
        return 0

    def request_stop(self) -> None:
        self.shutdown.set()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Binance USDⓈ-M Futures trend/reversal service (read-only)")
    p.add_argument("--config", default=os.getenv("TREND_CONFIG") or None, help="path to config.json")
    p.add_argument("--env", default=None, help="environment name (live/testnet); default TREND_ENV/BOT_ENV/live")
    p.add_argument("--once", action="store_true", help="warmup + one snapshot + exit (REST only)")
    p.add_argument("--symbols", default=None, help="debug: comma-separated symbols override (does not read bots DB)")
    p.add_argument("--log-level", default=os.getenv("TREND_LOG_LEVEL", "INFO"))
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config(args.config)
    override = None
    if args.symbols:
        override = [s.strip() for s in args.symbols.split(",") if s.strip()]
    svc = TrendService(cfg, env=args.env, symbols_override=override)
    try:
        return asyncio.run(svc.run(once=args.once))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
