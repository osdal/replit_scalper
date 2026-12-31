"""Динамическая вселенная trend-сервиса: только символы из таблицы `bots`.

Сервис ничего не пишет в БД: открываем SQLite в режиме read-only. При
появлении новой строки в `bots` сервис подхватывает символ на следующем
опросе (см. service.universe_refresh_sec в конфиге).
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,30}$")


class UniverseError(RuntimeError):
    pass


def env_name(explicit: str | None = None) -> str:
    env = (explicit or os.getenv("TREND_ENV") or os.getenv("BOT_ENV") or "live").strip().lower()
    return env or "live"


def default_db_path(env: str | None = None) -> Path:
    """Путь к БД окружения. Для live — data/bot_live.db, для testnet — data/bot.db."""
    e = (env or env_name()).strip().lower()
    env_override = os.getenv("TREND_DB_PATH")
    if env_override:
        return Path(env_override).expanduser()
    data_dir = Path(os.getenv("TREND_DATA_DIR") or (PROJECT_ROOT / "data"))
    return data_dir / ("bot_live.db" if e == "live" else "bot.db")


def gate_path(env: str | None = None) -> Path:
    """Общий с ботами AccountGate: bot/data/binance_gate_<env>.json.*."""
    env_override = os.getenv("TREND_GATE_PATH")
    if env_override:
        return Path(env_override).expanduser()
    e = (env or env_name()).strip().lower()
    return PROJECT_ROOT / "bot" / "data" / f"binance_gate_{e}.json"


def snapshot_path(env: str | None = None) -> Path:
    env_override = os.getenv("TREND_SNAPSHOT_PATH")
    if env_override:
        return Path(env_override).expanduser()
    e = (env or env_name()).strip().lower()
    data_dir = Path(os.getenv("TREND_DATA_DIR") or (PROJECT_ROOT / "data"))
    return data_dir / f"trend_{e}.json"


def decisions_log_path(env: str | None = None) -> Path:
    env_override = os.getenv("TREND_DECISIONS_LOG")
    if env_override:
        return Path(env_override).expanduser()
    e = (env or env_name()).strip().lower()
    log_dir = Path(os.getenv("TREND_LOG_DIR") or (PROJECT_ROOT / "logs"))
    return log_dir / f"trend_decisions_{e}.jsonl"


def lock_path(env: str | None = None) -> Path:
    env_override = os.getenv("TREND_LOCK_PATH")
    if env_override:
        return Path(env_override).expanduser()
    e = (env or env_name()).strip().lower()
    data_dir = Path(os.getenv("TREND_DATA_DIR") or (PROJECT_ROOT / "data"))
    return data_dir / f"trend_{e}.lock"


def normalize_symbols(rows: Iterable[object]) -> list[str]:
    out: set[str] = set()
    for row in rows:
        if isinstance(row, (tuple, list)):
            row = row[0] if row else ""
        sym = str(row or "").strip().upper()
        if sym and _SYMBOL_RE.match(sym):
            out.add(sym)
    return sorted(out)


def load_universe_from_db(db_path: str | Path | None = None) -> list[str]:
    """Читает DISTINCT symbol из таблицы bots. БД только на чтение."""
    path = Path(db_path) if db_path else default_db_path()
    if not path.exists():
        raise UniverseError(f"database not found: {path}")
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error as e:
        raise UniverseError(f"cannot open database {path}: {e}") from e
    try:
        try:
            cur = con.execute(
                "SELECT DISTINCT symbol FROM bots "
                "WHERE symbol IS NOT NULL AND TRIM(symbol) != ''"
            )
        except sqlite3.Error as e:
            raise UniverseError(f"cannot read bots table: {e}") from e
        return normalize_symbols(cur.fetchall())
    finally:
        con.close()


class UniverseTracker:
    """Хранит последнюю успешно прочитанную вселенную и diff при обновлении."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.symbols: list[str] = []
        self.loaded = False
        self.last_error: str | None = None

    def refresh(self) -> dict[str, object]:
        try:
            new_symbols = load_universe_from_db(self.db_path)
        except Exception as e:  # БД может быть временно залочена/недоступна
            self.last_error = str(e)
            return {
                "ok": False,
                "error": self.last_error,
                "symbols": list(self.symbols),
                "added": [],
                "removed": [],
            }
        old = set(self.symbols)
        new = set(new_symbols)
        added = sorted(new - old)
        removed = sorted(old - new)
        changed = added or removed or not self.loaded
        self.symbols = new_symbols
        self.loaded = True
        self.last_error = None
        return {
            "ok": True,
            "error": None,
            "symbols": list(new_symbols),
            "added": added,
            "removed": removed,
            "changed": changed,
        }
