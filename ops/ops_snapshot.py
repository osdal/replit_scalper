"""Read-only Ops snapshot: файлы состояния/метрик -> один JSON для страницы «Контроль».

Никаких запросов к Binance и никаких записей: только чтение файлов и SQLite
(``mode=ro``). Используется отдельным сервисом ``ops/ops_server.py``.

Источники:
  bot/data/binance_gate_live.json.*   вес/баны (все живые процессы)
  bot/state_live_*.json               открытые reverse-цепочки
  data/chain_debt_live.csv            агрегат долга цепочек (cron, hourly)
  data/chain_debt_income_live.json    income-кэш для долга по символам
  data/quant_status_live.csv          Quantitative Rules locks (cron)
  data/daily_exchange_pnl.csv         net по дням
  data/binance_ban_events_live.log    история банов
  data/global_limits_live.json        глобальные лимиты
  data/bot_live.db                    bots (heartbeat/current_price/open position)
  bot/logs/events.log                 лента событий ботов
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Переиспользуем проверенную логику chain_debt_snapshot (только stdlib).
_BOT_DIR = Path(__file__).resolve().parents[1] / "bot"
if str(_BOT_DIR) not in sys.path:
    sys.path.insert(0, str(_BOT_DIR))
import chain_debt_snapshot as chain_debt  # noqa: E402

ISO = "%Y-%m-%dT%H:%M:%SZ"

# Пороги предупреждений (можно переопределить env).
WEIGHT_LIMIT = int(os.getenv("BINANCE_WEIGHT_LIMIT_1M", "2400") or 2400)
WEIGHT_WARN_RATIO = float(os.getenv("OPS_WEIGHT_WARN", "0.50"))
WEIGHT_CRIT_RATIO = float(os.getenv("OPS_WEIGHT_CRIT", "0.75"))
GATE_STALE_SEC = 60.0
HEARTBEAT_WARN_SEC = 120.0
HEARTBEAT_CRIT_SEC = 300.0
CHAIN_DEPTH_WARN = 5
CHAIN_DEPTH_CRIT = 6
# Долг одной цепочки — в % от кошелька (а не фиксированные $).
CHAIN_DEBT_WARN_PCT = float(os.getenv("OPS_CHAIN_DEBT_WARN_PCT", "3"))
CHAIN_DEBT_CRIT_PCT = float(os.getenv("OPS_CHAIN_DEBT_CRIT_PCT", "6"))
# Фолбэк, если кошелёк неизвестен/нулевой: старые абсолютные пороги.
CHAIN_DEBT_WARN_USD = float(os.getenv("OPS_CHAIN_DEBT_WARN_USD", "-1"))
CHAIN_DEBT_CRIT_USD = float(os.getenv("OPS_CHAIN_DEBT_CRIT_USD", "-2"))
# Суммарный долг всех цепочек — в % от кошелька.
TOTAL_DEBT_WARN_PCT = float(os.getenv("OPS_TOTAL_DEBT_WARN_PCT", "40"))
TOTAL_DEBT_CRIT_PCT = float(os.getenv("OPS_TOTAL_DEBT_CRIT_PCT", "60"))
DAILY_NET_WARN_USD = -3.0
DAILY_NET_CRIT_USD = -5.0
FILE_STALE_SEC = {
    "chain_debt_live.csv": 90 * 60,
    "chain_debt_income_live.json": 2 * 60 * 60,
    "quant_status_live.csv": 30 * 60,
    "daily_exchange_pnl.csv": 26 * 60 * 60,
}
# Пишется только при бане: возраст ничего не значит, важен сам факт наличия.
EVENT_DRIVEN_FILES = ("binance_ban_events_live.log",)
EVENTS_TAIL_BYTES = 300_000
EVENTS_LIMIT = 60
MONEY_ROWS = 14
TOP_CHAINS = 10

_LEVEL_ORDER = {"ok": 0, "info": 0, "warn": 1, "crit": 2}
_CRIT_EVENTS = {
    "REVERSE_CHAIN_RETRY_EXHAUSTED",
    "REVERSE_CHAIN_STOP",
    "BAN",
    "RATE_LIMIT",
    "ERROR",
}
_WARN_EVENTS = {
    "SL_HIT",
    "SL_CLOSE",
    "REVERSE_OPEN",
    "REVERSE_CHAIN_OPEN",
    "REVERSE_SKIP",
    "GRACEFUL_STOP_REQUESTED",
}


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _wallet_value(value: Any) -> Optional[float]:
    """Кошелёк для относительных порогов: только положительное число."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _debt_limits(wallet: Optional[float], warn_pct: float, crit_pct: float,
                 fallback_warn: float, fallback_crit: float) -> Tuple[float, float]:
    """Пороги долга в $: отрицательные доли кошелька, иначе — фолбэк."""
    if wallet is None or wallet <= 0:
        return fallback_warn, fallback_crit
    return -wallet * warn_pct / 100.0, -wallet * crit_pct / 100.0


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime(ISO)


def _parse_ts(value: Any) -> Optional[float]:
    """ISO/`YYYY-MM-DD HH:MM:SS` (naive = UTC) -> epoch seconds."""
    if value in (None, ""):
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s.replace(" ", "T", 1))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _age(path: Path, now: float) -> Optional[float]:
    try:
        return max(0.0, now - path.stat().st_mtime)
    except OSError:
        return None


def _read_json(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _read_csv(path: Path) -> List[dict]:
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def _worst(levels: Iterable[str]) -> str:
    out = "ok"
    for level in levels:
        if _LEVEL_ORDER.get(level, 0) > _LEVEL_ORDER.get(out, 0):
            out = level
    return out


def _file_health(root: Path, now: float) -> Tuple[List[dict], List[dict]]:
    """Возвращает (files, warnings) по свежести обязательных источников."""
    files: List[dict] = []
    warnings: List[dict] = []
    for rel in EVENT_DRIVEN_FILES:
        path = root / "data" / rel
        if not path.exists():
            files.append({"name": rel, "age_sec": None, "status": "warn",
                          "missing": True, "event_driven": True})
            warnings.append({"level": "warn", "area": "files", "message": f"{rel}: файл отсутствует"})
        else:
            files.append({"name": rel, "age_sec": round(_age(path, now) or 0.0, 1),
                          "status": "ok", "missing": False, "event_driven": True})
    for rel, max_age in FILE_STALE_SEC.items():
        # chain_debt/quant/daily лежат в data/; gate-файлы — отдельно.
        path = root / "data" / rel
        age = _age(path, now)
        if age is None:
            status = "crit" if rel in (
                "chain_debt_live.csv", "quant_status_live.csv", "daily_exchange_pnl.csv"
            ) else "warn"
            files.append({"name": rel, "age_sec": None, "status": status, "missing": True})
            warnings.append({"level": status, "area": "files", "message": f"{rel}: файл отсутствует"})
            continue
        if rel in ("quant_status_live.csv", "daily_exchange_pnl.csv"):
            status = "ok" if age <= max_age else "warn"
        else:
            status = "ok" if age <= max_age else ("warn" if age <= 2 * max_age else "crit")
        files.append({
            "name": rel, "age_sec": round(age, 1), "status": status, "missing": False,
        })
        if status != "ok":
            warnings.append({
                "level": status, "area": "files",
                "message": f"{rel}: возраст {age/60:.0f} мин (порог {max_age/60:.0f} мин)",
            })
    return files, warnings


def _health(root: Path, bots: dict, now: float) -> dict:
    gate_files = glob.glob(str(root / "bot/data/binance_gate_live.json.*"))
    fresh: List[Tuple[float, dict, str]] = []
    stale = 0
    for path in gate_files:
        data = _read_json(Path(path))
        if not isinstance(data, dict):
            continue
        ts = _f(data.get("ts"))
        if now - ts > GATE_STALE_SEC:
            stale += 1
            continue
        fresh.append((ts, data, os.path.basename(path)))

    used = max((int(_f(d.get("used_weight_1m"))) for _, d, _ in fresh), default=0)
    ban_until_ms = max((int(_f(d.get("ban_until_ms"))) for _, d, _ in fresh), default=0)
    ban_active = ban_until_ms > now * 1000
    ratio = used / WEIGHT_LIMIT if WEIGHT_LIMIT else 0.0
    if not fresh:
        weight_status = "crit"
    elif ratio >= WEIGHT_CRIT_RATIO:
        weight_status = "crit"
    elif ratio >= WEIGHT_WARN_RATIO:
        weight_status = "warn"
    else:
        weight_status = "ok"

    files, warnings = _file_health(root, now)

    # Последний бан из журнала (даже если уже истёк) — для ленты/контекста.
    ban_log = root / "data/binance_ban_events_live.log"
    last_ban_ts = None
    try:
        with open(ban_log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64_000))
            tail = fh.read().decode("utf-8", "replace").splitlines()
        for line in reversed(tail):
            m = re.match(r"^(\S+)", line)
            if m:
                last_ban_ts = _parse_ts(m.group(1))
                if last_ban_ts is not None:
                    break
    except OSError:
        pass

    if ban_active:
        warnings.append({"level": "crit", "area": "ban", "message": f"активный бан до {_iso(ban_until_ms/1000)}"})
    if weight_status != "ok":
        warnings.append({
            "level": weight_status, "area": "weight",
            "message": f"вес {used}/{WEIGHT_LIMIT} ({ratio*100:.0f}%)",
        })
    if not fresh:
        warnings.append({"level": "crit", "area": "weight", "message": "нет свежих gate-файлов (<60с)"})
    if bots.get("stale_heartbeats", 0):
        warnings.append({
            "level": "warn", "area": "bots",
            "message": f"heartbeat > {HEARTBEAT_WARN_SEC:.0f}с у {bots['stale_heartbeats']} бот(ов)",
        })

    quant = _quant_status(root, now)
    if quant["active_locks"]:
        warnings.append({
            "level": "warn", "area": "quant",
            "message": f"Quantitative Rules locks: {quant['active_locks']}",
        })

    status = _worst(
        [weight_status, "crit" if ban_active else "ok", *[f["status"] for f in files]]
        + ["warn" if bots.get("stale_heartbeats") else "ok"]
        + ["warn" if quant["active_locks"] else "ok"]
    )
    return {
        "status": status,
        "weight": {
            "used": used,
            "limit": WEIGHT_LIMIT,
            "ratio": round(ratio, 4),
            "status": weight_status,
            "fresh_files": len(fresh),
            "stale_files": stale,
            "newest_file": fresh[-1][2] if fresh else None,
        },
        "ban": {
            "active": ban_active,
            "until": _iso(ban_until_ms / 1000) if ban_active else None,
            "last_event": _iso(last_ban_ts) if last_ban_ts else None,
            "last_event_age_sec": round(now - last_ban_ts, 1) if last_ban_ts else None,
        },
        "bots": bots,
        "quant": quant,
        "files": files,
        "warnings": warnings,
    }


def _bots(root: Path, now: float) -> dict:
    db = root / "data/bot_live.db"
    empty = {
        "total": 0, "running": 0, "armed": 0, "open_positions": 0,
        "stale_heartbeats": 0, "stale": [], "db_ok": False,
    }
    if not db.exists():
        return empty
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT symbol,is_running,last_heartbeat,current_price,position,armed,mode "
                "FROM bots ORDER BY symbol"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return empty

    out = dict(empty, db_ok=True, total=len(rows))
    stale: List[dict] = []
    for row in rows:
        running = bool(row["is_running"])
        armed = bool(row["armed"])
        pos = None
        if row["position"]:
            try:
                pos = json.loads(row["position"])
            except (TypeError, ValueError):
                pos = None
        if running:
            out["running"] += 1
        if armed:
            out["armed"] += 1
        if pos and _f(pos.get("remaining_qty")) > 0:
            out["open_positions"] += 1
        if running:
            hb = _parse_ts(row["last_heartbeat"])
            age = None if hb is None else now - hb
            if hb is None or age > HEARTBEAT_WARN_SEC:
                stale.append({
                    "symbol": row["symbol"],
                    "age_sec": None if age is None else round(age, 1),
                    "level": "crit" if (age is None or age > HEARTBEAT_CRIT_SEC) else "warn",
                })
    stale.sort(key=lambda x: -(x["age_sec"] or 10**9))
    out["stale_heartbeats"] = len(stale)
    out["stale"] = stale[:10]
    return out


def _quant_status(root: Path, now: float) -> dict:
    rows = _read_csv(root / "data/quant_status_live.csv")
    if not rows:
        return {"last_row": None, "active_locks": 0, "locked": []}
    last = rows[-1]
    locked: List[dict] = []
    # CSV: time,symbol(ACCOUNT),indicator(<SYMBOL>),value(<python-repr locked>),...
    # Блокировки лежат в поле value, а колонка isLocked обычно пустая.
    for row in rows[-200:]:
        sym = (row.get("indicator") or "").strip()
        if not sym or sym.lower() == "none":
            continue
        raw = row.get("value") or ""
        if "'isLocked': True" not in raw and '"isLocked": true' not in raw:
            continue
        ts = _parse_ts((row.get("time") or "").strip())
        if ts is None or now - ts > 24 * 3600:
            continue
        recover = [int(x) for x in re.findall(r"'plannedRecoverTime':\s*(\d+)", raw)]
        if recover and max(recover) <= now * 1000:
            continue
        indicators = re.findall(r"'indicator':\s*'([^']+)'", raw)
        locked.append({
            "symbol": sym,
            "time": row.get("time"),
            "indicators": indicators,
            "recover_until": _iso(max(recover) / 1000) if recover else None,
        })
    return {
        "last_row": last.get("time"),
        "active_locks": len(locked),
        "locked": locked[:10],
    }


def _chains(root: Path, bots: dict, now: float) -> dict:
    states = chain_debt.load_states(str(root / "bot/state_live_*.json"))
    open_states = [s for s in states if _f(s.get("remaining_qty")) > 0]
    entry_ms = chain_debt.open_chain_entry_ms(open_states, str(root / "data/bot_live.db"))
    income_state = chain_debt.load_income_state(str(root / "data/chain_debt_income_live.json"))
    income_rows = list(income_state.get("rows") or [])

    prices: Dict[str, float] = {}
    db = root / "data/bot_live.db"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                for sym, px in con.execute("SELECT symbol,current_price FROM bots"):
                    if px is not None:
                        prices[str(sym)] = _f(px)
            finally:
                con.close()
        except sqlite3.Error:
            pass

    csv_rows = _read_csv(root / "data/chain_debt_live.csv")
    last = csv_rows[-1] if csv_rows else {}
    wallet = _wallet_value(last.get("wallet_usd")) if last else None
    chain_warn_usd, chain_crit_usd = _debt_limits(
        wallet, CHAIN_DEBT_WARN_PCT, CHAIN_DEBT_CRIT_PCT,
        CHAIN_DEBT_WARN_USD, CHAIN_DEBT_CRIT_USD,
    )

    out_rows: List[dict] = []
    for s in open_states:
        sym = str(s.get("symbol") or "").upper()
        qty = _f(s.get("remaining_qty"))
        entry = _f(s.get("entry_price"))
        step = int(_f(s.get("reverse_chain_step")))
        depth = step + 1 if s.get("is_reverse") else 1
        direction = str(s.get("direction") or "")
        price = prices.get(sym) or entry
        notional = abs(qty * price)
        sign = 1.0 if direction.upper() == "LONG" else -1.0
        unrealized = (price - entry) * qty * sign if entry and price else 0.0
        opened = _parse_ts(s.get("opened_at"))
        age = now - opened if opened else None

        debt = None
        if sym in entry_ms:
            debt = chain_debt.sum_income_for_symbols(income_rows, {sym: entry_ms[sym]})
            debt = round(debt, 4)

        debt_pct = round(debt / wallet * 100.0, 4) if debt is not None and wallet else None
        level = "ok"
        if depth >= CHAIN_DEPTH_CRIT or (debt is not None and debt <= chain_crit_usd):
            level = "crit"
        elif depth >= CHAIN_DEPTH_WARN or (debt is not None and debt <= chain_warn_usd):
            level = "warn"
        out_rows.append({
            "symbol": sym,
            "depth": depth,
            "step": step,
            "direction": direction,
            "qty": round(qty, 8),
            "entry": entry,
            "price": round(price, 8),
            "notional_usd": round(notional, 4),
            "unrealized_usd": round(unrealized, 4),
            "debt_usd": debt,
            "debt_pct_wallet": debt_pct,
            "age_sec": None if age is None else round(age, 1),
            "level": level,
            "debt_known": debt is not None,
        })

    out_rows.sort(key=lambda r: (r["debt_usd"] is None, r["debt_usd"] or 0.0))
    computed_debt = sum(r["debt_usd"] or 0.0 for r in out_rows)
    total_debt = (
        round(_f(last.get("sum_realized_income_usd"), computed_debt), 4)
        if last and last.get("sum_realized_income_usd") not in ("", None)
        else round(computed_debt, 4)
    )
    debt_pct_wallet = round(total_debt / wallet * 100.0, 4) if wallet else None
    total_level = "ok"
    if debt_pct_wallet is not None:
        if debt_pct_wallet <= -TOTAL_DEBT_CRIT_PCT:
            total_level = "crit"
        elif debt_pct_wallet <= -TOTAL_DEBT_WARN_PCT:
            total_level = "warn"
    summary = {
        "chains": int(_f(last.get("chains"), len(out_rows))) if last else len(out_rows),
        "depth_ge4": int(_f(last.get("chains_depth_ge4"))) if last else sum(1 for r in out_rows if r["depth"] >= 4),
        "sum_notional_usd": round(_f(last.get("sum_notional_usd"), sum(r["notional_usd"] for r in out_rows)), 4),
        "sum_unrealized_usd": round(_f(last.get("sum_unrealized_usd"), sum(r["unrealized_usd"] for r in out_rows)), 4),
        "wallet_usd": round(wallet, 4) if wallet is not None else None,
        "debt_usd": total_debt,
        "debt_pct_wallet": debt_pct_wallet,
        "total_debt_usd": total_debt,
        "total_debt_level": total_level,
        "thresholds": {
            "chain_debt_warn_pct": CHAIN_DEBT_WARN_PCT,
            "chain_debt_crit_pct": CHAIN_DEBT_CRIT_PCT,
            "chain_debt_warn_usd": round(chain_warn_usd, 4),
            "chain_debt_crit_usd": round(chain_crit_usd, 4),
            "total_debt_warn_pct": TOTAL_DEBT_WARN_PCT,
            "total_debt_crit_pct": TOTAL_DEBT_CRIT_PCT,
            "total_debt_warn_usd": round(-wallet * TOTAL_DEBT_WARN_PCT / 100.0, 4) if wallet else None,
            "total_debt_crit_usd": round(-wallet * TOTAL_DEBT_CRIT_PCT / 100.0, 4) if wallet else None,
        },
        "income_complete": str(last.get("income_complete", "")) == "1" if last else None,
        "income_covered_from": last.get("income_covered_from") or None,
        "snapshot_ts": last.get("ts_utc") or None,
        "entries_matched": len(entry_ms),
        "entries_total": len(out_rows),
        "missing_debt": sum(1 for r in out_rows if r["debt_usd"] is None),
    }
    top = out_rows[:TOP_CHAINS]
    warnings: List[dict] = []
    crit = sum(1 for r in out_rows if r["level"] == "crit")
    warn = sum(1 for r in out_rows if r["level"] == "warn")
    if crit:
        warnings.append({"level": "crit", "area": "chains", "message": f"цепочки в crit: {crit}"})
    if warn:
        warnings.append({"level": "warn", "area": "chains", "message": f"цепочки в warn: {warn}"})
    if total_level != "ok" and debt_pct_wallet is not None:
        warnings.append({
            "level": total_level, "area": "chains",
            "message": (
                f"суммарный долг цепочек {total_debt:.2f}$ = {debt_pct_wallet:.1f}% кошелька "
                f"(warn {TOTAL_DEBT_WARN_PCT:.0f}% / crit {TOTAL_DEBT_CRIT_PCT:.0f}%)"
            ),
        })
    if summary["missing_debt"]:
        warnings.append({
            "level": "warn", "area": "chains",
            "message": f"долг неизвестен для {summary['missing_debt']} цепочек (нет entry_time в trades)",
        })
    return {
        "summary": summary, "top": top, "warnings": warnings,
        "status": _worst([*(r["level"] for r in out_rows), total_level]),
    }


def _money(root: Path) -> dict:
    rows = _read_csv(root / "data/daily_exchange_pnl.csv")
    parsed: List[dict] = []
    for row in rows:
        try:
            parsed.append({
                "date": row.get("date"),
                "realized": _f(row.get("realized")),
                "commission": _f(row.get("commission")),
                "funding": _f(row.get("funding")),
                "net": _f(row.get("net")),
                "wallet": _f(row.get("wallet")) if row.get("wallet") not in ("", None) else None,
            })
        except (TypeError, ValueError):
            continue
    parsed.sort(key=lambda r: str(r["date"]))
    last14 = parsed[-MONEY_ROWS:]
    last7 = parsed[-7:]
    total = sum(r["net"] for r in parsed)
    net7 = sum(r["net"] for r in last7)
    worst = min(parsed, key=lambda r: r["net"]) if parsed else None
    last = parsed[-1] if parsed else None
    level = "ok"
    if last and last["net"] <= DAILY_NET_CRIT_USD:
        level = "crit"
    elif last and last["net"] <= DAILY_NET_WARN_USD:
        level = "warn"
    warnings = []
    if level != "ok":
        warnings.append({
            "level": level, "area": "money",
            "message": f"net за {last['date']}: {last['net']:+.2f} USD",
        })
    return {
        "rows": last14,
        "last": last,
        "totals": {
            "all_days": len(parsed),
            "total_net_usd": round(total, 4),
            "net7_usd": round(net7, 4),
            "worst_day": worst,
        },
        "thresholds": {"warn": DAILY_NET_WARN_USD, "crit": DAILY_NET_CRIT_USD},
        "warnings": warnings,
        "status": level,
    }


def _tail_lines(path: Path, max_bytes: int) -> List[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = text.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # первая строка могла обрезаться
    return lines


def _events(root: Path, now: float) -> List[dict]:
    events: List[dict] = []
    line_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+\[([^\]]+)\]\s+(\S+)\s*\|\s*(.*)$")
    for line in _tail_lines(root / "bot/logs/events.log", EVENTS_TAIL_BYTES):
        m = line_re.match(line)
        if not m:
            continue
        ts_raw, symbol, kind, text = m.groups()
        ts = _parse_ts(ts_raw)
        level = "info"
        if kind in _CRIT_EVENTS:
            level = "crit"
        elif kind in _WARN_EVENTS:
            level = "warn"
        events.append({
            "ts": ts_raw,
            "epoch": ts,
            "level": level,
            "source": "events",
            "symbol": symbol,
            "kind": kind,
            "text": text,
        })

    # Баны: первая строка из пары BAN + TELEGRAM; берём только технические BAN-строки.
    for line in _tail_lines(root / "data/binance_ban_events_live.log", 128_000):
        m = re.match(r"^(\S+)\s+BAN until=(\d+)\s+weight=(\d+)/(\d+)\s+bots=(\d+)", line)
        if not m:
            continue
        ts_raw, until_ms, weight, limit, bots = m.groups()
        ts = _parse_ts(ts_raw)
        events.append({
            "ts": ts_raw,
            "epoch": ts,
            "level": "crit",
            "source": "ban",
            "symbol": "BINANCE",
            "kind": "BAN",
            "text": f"until={_iso(int(until_ms)/1000)} weight={weight}/{limit} bots={bots}",
        })

    events.sort(key=lambda e: e["epoch"] or 0, reverse=True)
    return events[:EVENTS_LIMIT]


def build_snapshot(root: str | Path | None = None, now: Optional[float] = None) -> dict:
    root_path = Path(root or os.getenv("OPS_ROOT", "/opt/trading-bot"))
    current = time.time() if now is None else float(now)
    bots = _bots(root_path, current)
    health = _health(root_path, bots, current)
    chains = _chains(root_path, bots, current)
    money = _money(root_path)
    events = _events(root_path, current)
    warnings = (
        list(health["warnings"])
        + list(chains["warnings"])
        + list(money["warnings"])
    )
    status = _worst([health["status"], chains["status"], money["status"]])
    return {
        "generated_at": _iso(current),
        "root": str(root_path),
        "status": status,
        "cache_age_sec": 0.0,
        "health": health,
        "chains": chains,
        "money": money,
        "events": events,
        "warnings": warnings,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only ops snapshot (no network)")
    ap.add_argument("--root", default=os.getenv("OPS_ROOT", "/opt/trading-bot"))
    ap.add_argument("--pretty", action="store_true")
    args = ap.parse_args(argv)
    snap = build_snapshot(args.root)
    if args.pretty:
        print(json.dumps(snap, ensure_ascii=False, indent=1))
    else:
        h = snap["health"]
        c = snap["chains"]
        m = snap["money"]
        print(json.dumps({
            "status": snap["status"],
            "weight": h["weight"],
            "ban": h["ban"],
            "bots": {k: h["bots"][k] for k in ("total", "running", "open_positions", "stale_heartbeats")},
            "chains": c["summary"],
            "money_last": m["last"],
            "events": len(snap["events"]),
            "warnings": snap["warnings"],
        }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
