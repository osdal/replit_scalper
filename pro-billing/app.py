#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PRO billing / access service for ai-chart.duckdns.org/pro.

Стек: только стандартная библиотека Python + SQLite.
Наружу отдаётся Caddy:
  - /pro       -> эта же страница (Caddy strips /pro)
  - /pro-api/* -> API (Caddy strips /pro-api)
  - /pro/admin -> админка

Оплата: USDT BEP20, 1 USDT = 1 сутки, уникальная сумма-инвойс,
автоматическое подтверждение через BSC JSON-RPC.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import traceback
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except Exception as _crypto_exc:  # noqa: BLE001
    serialization = None  # type: ignore[assignment]
    Ed25519PrivateKey = None  # type: ignore[assignment]
    _CRYPTO_IMPORT_ERROR = str(_crypto_exc)
else:
    _CRYPTO_IMPORT_ERROR = ""

# ───────────────────────────── конфигурация ─────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.environ.get("PRO_BILLING_DATA_DIR") or os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.environ.get("PRO_BILLING_DB") or os.path.join(DATA_DIR, "billing.db")

HOST = os.environ.get("PRO_BILLING_HOST", "127.0.0.1")
PORT = int(os.environ.get("PRO_BILLING_PORT", "5110"))

WALLET_ADDRESS = (os.environ.get("PRO_BILLING_WALLET_ADDRESS") or "").strip()
USDT_CONTRACT = (
    os.environ.get("PRO_BILLING_USDT_CONTRACT")
    or "0x55d398326f99059fF775485246999027B3197955"
).strip()
CHAIN_ID = int(os.environ.get("PRO_BILLING_CHAIN_ID", "56"))
CONFIRMATIONS = max(1, int(os.environ.get("PRO_BILLING_CONFIRMATIONS", "5")))
INVOICE_TTL_SEC = max(60, int(os.environ.get("PRO_BILLING_INVOICE_TTL_SEC", "1800")))
MATCH_GRACE_SEC = max(0, int(os.environ.get("PRO_BILLING_MATCH_GRACE_SEC", "3600")))
POLL_SEC = max(2.0, float(os.environ.get("PRO_BILLING_POLL_SEC", "10")))
MAX_DAYS = max(1, int(os.environ.get("PRO_BILLING_MAX_DAYS", "365")))
SESSION_TTL_DAYS = max(1, int(os.environ.get("PRO_BILLING_SESSION_TTL_DAYS", "30")))
SCAN_LOOKBACK_BLOCKS = max(100, int(os.environ.get("PRO_BILLING_SCAN_LOOKBACK_BLOCKS", "6000")))
SCAN_CHUNK_BLOCKS = max(10, int(os.environ.get("PRO_BILLING_SCAN_CHUNK_BLOCKS", "500")))
SCAN_MAX_CHUNKS_PER_POLL = max(1, int(os.environ.get("PRO_BILLING_SCAN_MAX_CHUNKS_PER_POLL", "20")))

LICENSE_PRIVATE_KEY_PATH = (
    os.environ.get("PRO_BILLING_LICENSE_PRIVATE_KEY")
    or os.path.join(DATA_DIR, "license_ed25519_private.pem")
)
ACTIVATION_CODE_TTL_SEC = max(60, int(os.environ.get("PRO_BILLING_ACTIVATION_CODE_TTL_SEC", "86400")))
LICENSE_MAX_ACTIVE_PAIRS = max(1, int(os.environ.get("PRO_BILLING_LICENSE_MAX_ACTIVE_PAIRS", "66")))
ARCHIVE_PATH = (
    os.environ.get("PRO_BILLING_ARCHIVE")
    or os.path.join(BASE_DIR, "downloads", "ai-chart-terminal.zip")
)
MANIFEST_PATH = (
    os.environ.get("PRO_BILLING_MANIFEST")
    or os.path.join(os.path.dirname(ARCHIVE_PATH), "manifest.json")
)

# Рекламные баннеры клиентов (показ на сайте и во всех локальных дашбордах).
BANNERS_DIR = os.environ.get("PRO_BILLING_BANNERS_DIR") or os.path.join(DATA_DIR, "banners")
BANNER_PC_SIZE = (1920, 200)
BANNER_MOBILE_SIZE = (720, 160)
BANNER_PC_MAX_BYTES = 2 * 1024 * 1024
BANNER_MOBILE_MAX_BYTES = 1 * 1024 * 1024
BANNER_MAX_LINK_LEN = 2048
BANNER_JSON_MAX_BYTES = 6 * 1024 * 1024
BANNER_REPLACE_COOLDOWN_SEC = 24 * 60 * 60
BANNER_ADMIN_URL = "https://ai-chart.duckdns.org/pro/admin"
KYIV_TZ = ZoneInfo("Europe/Kyiv") if ZoneInfo is not None else timezone(timedelta(hours=2))

RPC_URLS = [
    u.strip()
    for u in (
        os.environ.get("PRO_BILLING_RPC_URLS")
        or "https://bsc-dataseed.binance.org,https://bsc-dataseed1.defibit.io,https://bsc.publicnode.com"
    ).split(",")
    if u.strip()
]

TELEGRAM_CONFIG_PATH = os.environ.get(
    "PRO_BILLING_TELEGRAM_CONFIG", "/opt/trading-bot/data/registration_config.json"
)
TELEGRAM_MAX_AUTH_AGE_SEC = 24 * 60 * 60

DEV_MODE = os.environ.get("PRO_BILLING_DEV_MODE", "0") == "1"
TEST_MODE = os.environ.get("PRO_BILLING_TEST_MODE", "0") == "1"
DISABLE_WORKER = os.environ.get("PRO_BILLING_DISABLE_WORKER", "0") == "1"
ADMIN_TOKEN = (os.environ.get("PRO_BILLING_ADMIN_TOKEN") or "").strip()

ALLOWED_ORIGINS = {
    o.strip()
    for o in (
        os.environ.get("PRO_BILLING_ALLOWED_ORIGINS")
        or "https://ai-chart.duckdns.org,http://localhost:5110,http://127.0.0.1:5110"
    ).split(",")
    if o.strip()
}

USDT_DECIMALS = 18
USDT_SCALE = 10 ** USDT_DECIMALS
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
INSTALLATION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
ACTIVATION_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_stop_event = threading.Event()
_worker_wake = threading.Event()
_head_cache_lock = threading.Lock()
_head_cache = {"block": None, "ts": 0.0}
_block_ts_cache: dict[int, int] = {}
_license_key_lock = threading.Lock()
_license_key_cache: dict[str, object] = {}


class LicenseError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ───────────────────────────── утилиты ─────────────────────────────


def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def utc_now() -> str:
    return utc_now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")


def dt_to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def valid_address(value: str) -> bool:
    return bool(ADDRESS_RE.match((value or "").strip())) and int(value, 16) != 0


def wallet_configured() -> bool:
    return valid_address(WALLET_ADDRESS)


def wallet_topic() -> str:
    return "0x" + ("0" * 24) + WALLET_ADDRESS.lower().removeprefix("0x")


def format_units(units: int) -> str:
    """Отформатировать количество в базовых единицах USDT (18 знаков)."""
    whole, frac = divmod(units, USDT_SCALE)
    frac_s = f"{frac:018d}".rstrip("0")
    if not frac_s:
        return str(whole)
    return f"{whole}.{frac_s}"


def parse_days(value) -> int:
    if isinstance(value, bool):
        raise ValueError("invalid_days")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("invalid_days")
    try:
        days = int(value)
    except (TypeError, ValueError):
        raise ValueError("invalid_days")
    if days < 1 or days > MAX_DAYS:
        raise ValueError("invalid_days")
    return days


def compute_paid_until(current_iso: str | None, days: int) -> str:
    now = utc_now_dt()
    base = now
    cur = parse_iso(current_iso)
    if cur and cur > base:
        base = cur
    return dt_to_iso(base + timedelta(days=days))


def days_left(paid_until: str | None) -> int:
    cur = parse_iso(paid_until)
    if not cur:
        return 0
    rem = (cur - utc_now_dt()).total_seconds()
    if rem <= 0:
        return 0
    return max(1, int(math.ceil(rem / 86400.0)))


def is_paid_active(paid_until: str | None) -> bool:
    cur = parse_iso(paid_until)
    return bool(cur and cur > utc_now_dt())


def load_telegram_config() -> dict:
    cfg = {}
    try:
        with open(TELEGRAM_CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh) or {}
    except FileNotFoundError:
        cfg = {}
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] cannot read {TELEGRAM_CONFIG_PATH}: {exc}", flush=True)
        cfg = {}
    token = (
        os.environ.get("PRO_BILLING_BOT_TOKEN")
        or cfg.get("bot_token")
        or ""
    ).strip()
    username = (
        os.environ.get("PRO_BILLING_BOT_USERNAME")
        or cfg.get("bot_username")
        or ""
    ).strip().lstrip("@")
    return {"bot_token": token, "bot_username": username}


def admin_telegram_ids() -> list[str]:
    """Telegram chat_id админов для уведомлений о новых баннерах."""
    raw = os.environ.get("PRO_BILLING_ADMIN_TELEGRAM_ID") or ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _telegram_send_message(chat_id: str, text: str) -> bool:
    cfg = load_telegram_config()
    token = (cfg.get("bot_token") or "").strip()
    if not token:
        print("[WARN] admin telegram notify skipped: bot token is not configured", flush=True)
        return False
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
            return 200 <= int(resp.status) < 300
    except Exception as exc:  # noqa: BLE001
        # Не выводим URL/текст исключения: в URL может быть токен бота.
        code = getattr(exc, "code", None)
        print(
            f"[WARN] admin telegram notify failed: chat={chat_id} "
            f"error={type(exc).__name__} code={code}",
            flush=True,
        )
        return False


def notify_admin_banner_submitted(
    banner_row: sqlite3.Row,
    user_row: sqlite3.Row | None,
    *,
    event: str = "new",
) -> None:
    """Отправить админу в Telegram уведомление о баннере на проверке."""
    ids = admin_telegram_ids()
    if not ids:
        return
    title = (
        "✏️ Баннер изменён и ждёт проверки"
        if event == "update"
        else "🆕 Новый баннер ждёт проверки"
    )
    tg_id = int(user_row["telegram_id"]) if user_row is not None else 0
    username = (user_row["username"] if user_row is not None else "") or ""
    first_name = (user_row["first_name"] if user_row is not None else "") or ""
    owner = f"@{username}" if username else (first_name or "без имени")
    link = str(banner_row["link_url"] or banner_row["draft_link_url"] or "")
    if len(link) > 300:
        link = link[:297] + "…"
    text = (
        f"{title}\n"
        f"Баннер #{int(banner_row['id'])}\n"
        f"Пользователь: {owner} (tg_id {tg_id}, id {int(banner_row['user_id'])})\n"
        f"Ссылка: {link}\n"
        f"Проверить: {BANNER_ADMIN_URL}"
    )
    for chat_id in ids:
        threading.Thread(
            target=_telegram_send_message,
            args=(chat_id, text),
            daemon=True,
        ).start()


def verify_telegram_payload(payload: dict, bot_token: str) -> tuple[bool, str]:
    if not bot_token:
        return False, "Бот ещё не настроен: нет токена"
    check_hash = str(payload.get("hash") or "")
    if not check_hash:
        return False, "Отсутствует hash"
    ignored = {"hash", "consent"}
    data_check_string = "\n".join(
        f"{key}={payload[key]}"
        for key in sorted(payload)
        if key not in ignored and payload[key] is not None
    )
    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    expected = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, check_hash):
        return False, "Подпись Telegram не совпала"
    try:
        auth_date = int(payload.get("auth_date") or 0)
    except (TypeError, ValueError):
        return False, "Некорректная дата авторизации"
    if auth_date <= 0 or abs(time.time() - auth_date) > TELEGRAM_MAX_AUTH_AGE_SEC:
        return False, "Данные авторизации устарели — обновите страницу"
    try:
        telegram_id = int(payload.get("id") or 0)
    except (TypeError, ValueError):
        return False, "Некорректный telegram id"
    if telegram_id <= 0:
        return False, "Некорректный telegram id"
    return True, ""


# ───────────────────────────── база данных ─────────────────────────────


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_conn():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def db_tx():
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_schema() -> None:
    with db_conn() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                photo_url TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                paid_until TEXT,
                granted_days INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                last_seen_at TEXT,
                user_agent TEXT,
                ip TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

            CREATE TABLE IF NOT EXISTS invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                days INTEGER NOT NULL,
                amount_units TEXT NOT NULL,
                amount_display TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                wallet_address TEXT,
                tx_hash TEXT UNIQUE,
                block_number INTEGER,
                confirmations INTEGER,
                created_block INTEGER,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                paid_at TEXT,
                credited_days INTEGER,
                credited_until TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_pending_amount
                ON invoices(amount_units) WHERE status = 'pending';
            CREATE INDEX IF NOT EXISTS idx_invoices_user ON invoices(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status, expires_at);

            CREATE TABLE IF NOT EXISTS transfers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_hash TEXT NOT NULL,
                log_index INTEGER NOT NULL,
                from_address TEXT,
                to_address TEXT,
                amount_units TEXT NOT NULL,
                block_number INTEGER NOT NULL,
                invoice_id INTEGER,
                status TEXT NOT NULL DEFAULT 'detected',
                created_at TEXT NOT NULL,
                UNIQUE(tx_hash, log_index)
            );
            CREATE INDEX IF NOT EXISTS idx_transfers_status ON transfers(status);
            CREATE INDEX IF NOT EXISTS idx_transfers_block ON transfers(block_number);

            CREATE TABLE IF NOT EXISTS worker_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT,
                details TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activation_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                code_hash TEXT NOT NULL UNIQUE,
                code_hint TEXT,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                used_installation_id TEXT,
                revoked_at TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_activation_codes_user
                ON activation_codes(user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS installations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                installation_id TEXT NOT NULL UNIQUE,
                device_name TEXT,
                app_version TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                activated_at TEXT NOT NULL,
                last_seen_at TEXT,
                last_ip TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                revoked_at TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_installations_user
                ON installations(user_id, status);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_installations_active_user
                ON installations(user_id) WHERE status = 'active';

            CREATE TABLE IF NOT EXISTS banners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                installation_id TEXT NOT NULL,
                link_url TEXT NOT NULL,
                pc_file TEXT NOT NULL,
                pc_mime TEXT NOT NULL,
                pc_width INTEGER NOT NULL,
                pc_height INTEGER NOT NULL,
                pc_bytes INTEGER NOT NULL,
                mobile_file TEXT NOT NULL,
                mobile_mime TEXT NOT NULL,
                mobile_width INTEGER NOT NULL,
                mobile_height INTEGER NOT NULL,
                mobile_bytes INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'approved',
                rejection_reason TEXT,
                rules_accepted_at TEXT,
                last_change_at TEXT,
                approved_at TEXT,
                reviewed_at TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                draft_link_url TEXT,
                draft_pc_file TEXT,
                draft_pc_mime TEXT,
                draft_pc_width INTEGER NOT NULL DEFAULT 0,
                draft_pc_height INTEGER NOT NULL DEFAULT 0,
                draft_pc_bytes INTEGER NOT NULL DEFAULT 0,
                draft_mobile_file TEXT,
                draft_mobile_mime TEXT,
                draft_mobile_width INTEGER NOT NULL DEFAULT 0,
                draft_mobile_height INTEGER NOT NULL DEFAULT 0,
                draft_mobile_bytes INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_banners_user
                ON banners(user_id, deleted_at);

            CREATE TABLE IF NOT EXISTS banner_stats_daily (
                banner_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                impressions INTEGER NOT NULL DEFAULT 0,
                clicks INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (banner_id, day),
                FOREIGN KEY(banner_id) REFERENCES banners(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS user_gifts (
                user_id INTEGER PRIMARY KEY,
                amount_usd INTEGER NOT NULL,
                note TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            """
        )
        _migrate_schema(conn)
    os.makedirs(BANNERS_DIR, exist_ok=True)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Миграции для уже существующих БД (идемпотентно)."""
    user_cols = {
        r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()
    }
    if "granted_days" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN granted_days INTEGER NOT NULL DEFAULT 0"
        )
    banner_cols = {
        r["name"] for r in conn.execute("PRAGMA table_info(banners)").fetchall()
    }
    banner_additions = [
        ("status", "TEXT NOT NULL DEFAULT 'approved'"),
        ("rejection_reason", "TEXT"),
        ("rules_accepted_at", "TEXT"),
        ("last_change_at", "TEXT"),
        ("approved_at", "TEXT"),
        ("reviewed_at", "TEXT"),
        ("version", "INTEGER NOT NULL DEFAULT 1"),
        ("draft_link_url", "TEXT"),
        ("draft_pc_file", "TEXT"),
        ("draft_pc_mime", "TEXT"),
        ("draft_pc_width", "INTEGER NOT NULL DEFAULT 0"),
        ("draft_pc_height", "INTEGER NOT NULL DEFAULT 0"),
        ("draft_pc_bytes", "INTEGER NOT NULL DEFAULT 0"),
        ("draft_mobile_file", "TEXT"),
        ("draft_mobile_mime", "TEXT"),
        ("draft_mobile_width", "INTEGER NOT NULL DEFAULT 0"),
        ("draft_mobile_height", "INTEGER NOT NULL DEFAULT 0"),
        ("draft_mobile_bytes", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for col, ddl in banner_additions:
        if col not in banner_cols:
            conn.execute(f"ALTER TABLE banners ADD COLUMN {col} {ddl}")
    conn.execute(
        "UPDATE banners SET last_change_at = COALESCE(last_change_at, created_at) "
        "WHERE last_change_at IS NULL"
    )
    # Старые баннеры (до модерации) считаются одобренными.
    conn.execute(
        "UPDATE banners SET approved_at = COALESCE(approved_at, created_at) "
        "WHERE status = 'approved' AND approved_at IS NULL "
        "AND link_url <> '' AND pc_file <> '' AND mobile_file <> ''"
    )


def audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", details: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_log(actor, action, target, details, created_at) VALUES (?,?,?,?,?)",
        (actor, action, target, details, utc_now()),
    )


# ───────────────────────────── лицензии ─────────────────────────────


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(value: str) -> bytes:
    raw = str(value or "")
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad)


def ensure_license_key():
    """Загрузить или сгенерировать Ed25519-ключ подписи лицензий (PEM, 0600)."""
    with _license_key_lock:
        cached = _license_key_cache.get("key")
        if cached is not None:
            return cached
        if Ed25519PrivateKey is None or serialization is None:
            raise LicenseError(
                "license_crypto_unavailable",
                f"Модуль cryptography недоступен: {_CRYPTO_IMPORT_ERROR}",
                500,
            )
        path = LICENSE_PRIVATE_KEY_PATH
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        key = None
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                key = serialization.load_pem_private_key(fh.read(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise LicenseError("license_key_invalid", "Файл ключа лицензии не Ed25519", 500)
        else:
            key = Ed25519PrivateKey.generate()
            pem = key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            tmp_path = path + ".tmp"
            with open(tmp_path, "wb") as fh:
                fh.write(pem)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            print(f"[INFO] generated license signing key: {path}", flush=True)
        _license_key_cache["key"] = key
        return key


def license_public_key_pem() -> str:
    key = ensure_license_key()
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def license_key_id() -> str:
    pem = license_public_key_pem().encode("utf-8")
    return hashlib.sha256(pem).hexdigest()[:16]


def gift_amount_for_user(conn: sqlite3.Connection, user_id: int) -> int:
    """Назначенная администратором подаренная сумма в USD (1 USD = 1 день)."""
    try:
        row = conn.execute(
            "SELECT amount_usd FROM user_gifts WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return 0
    if not row:
        return 0
    try:
        return max(0, int(row["amount_usd"] or 0))
    except (TypeError, ValueError, IndexError):
        return 0


def paid_days_total_for_user(conn: sqlite3.Connection, user_id: int) -> int:
    """Сумма оплаченных дней (1 USDT = 1 день): инвойсы + подаренная админом сумма."""
    row = conn.execute(
        "SELECT COALESCE(SUM(credited_days), 0) AS total FROM invoices "
        "WHERE user_id = ? AND status = 'paid'",
        (int(user_id),),
    ).fetchone()
    try:
        total = int(row["total"] or 0)
    except (TypeError, ValueError, IndexError):
        total = 0
    return max(0, total) + gift_amount_for_user(conn, user_id)


def issue_license_token(
    user_row: sqlite3.Row,
    installation_id: str,
    conn: sqlite3.Connection | None = None,
) -> tuple[str, dict]:
    key = ensure_license_key()
    if conn is not None:
        paid_days_total = paid_days_total_for_user(conn, int(user_row["id"]))
    else:
        with db_conn() as own_conn:
            paid_days_total = paid_days_total_for_user(own_conn, int(user_row["id"]))
    payload = {
        "v": 1,
        "iss": "ai-chart.duckdns.org",
        "edition": "pro",
        "sub": int(user_row["telegram_id"]),
        "username": user_row["username"] or "",
        "installation_id": installation_id,
        "paid_until": user_row["paid_until"],
        "max_active_pairs": LICENSE_MAX_ACTIVE_PAIRS,
        # Лимит бесплатного ИИ: 10 использований за каждый оплаченный $1 (день).
        "paid_days_total": paid_days_total,
        "iat": int(time.time()),
    }
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    sig = key.sign(raw)
    token = f"{_b64u_encode(raw)}.{_b64u_encode(sig)}"
    return token, payload


def verify_license_token(token: str) -> dict:
    if not isinstance(token, str) or token.count(".") != 1:
        raise LicenseError("invalid_token", "Некорректный токен лицензии", 403)
    payload_part, sig_part = token.split(".", 1)
    try:
        raw = _b64u_decode(payload_part)
        sig = _b64u_decode(sig_part)
    except Exception:
        raise LicenseError("invalid_token", "Некорректный формат токена лицензии", 403)
    try:
        key = ensure_license_key()
        key.public_key().verify(sig, raw)
        payload = json.loads(raw.decode("utf-8"))
    except LicenseError:
        raise
    except Exception:
        raise LicenseError("invalid_token", "Подпись токена лицензии не совпала", 403)
    if not isinstance(payload, dict) or int(payload.get("v") or 0) != 1:
        raise LicenseError("invalid_token", "Неподдерживаемая версия лицензии", 403)
    if not payload.get("installation_id") or not payload.get("paid_until"):
        raise LicenseError("invalid_token", "Неполный токен лицензии", 403)
    return payload


def normalize_activation_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def activation_code_hash(code: str) -> str:
    return hashlib.sha256(normalize_activation_code(code).encode("utf-8")).hexdigest()


def generate_activation_code() -> str:
    raw = "".join(secrets.choice(ACTIVATION_CODE_ALPHABET) for _ in range(12))
    return f"PRO-{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def serialize_installation(row: sqlite3.Row | None) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "installation_id": row["installation_id"],
        "device_name": row["device_name"],
        "app_version": row["app_version"],
        "status": row["status"],
        "activated_at": row["activated_at"],
        "last_seen_at": row["last_seen_at"],
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
    }


def get_active_installation(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM installations WHERE user_id = ? AND status = 'active' "
        "ORDER BY id DESC LIMIT 1",
        (user_id,),
    ).fetchone()


def license_payload_for_user(user_id: int) -> dict:
    with db_conn() as conn:
        row = get_active_installation(conn, user_id)
    return {
        "edition": "pro",
        "max_active_pairs": LICENSE_MAX_ACTIVE_PAIRS,
        "installation": serialize_installation(row),
        "code_ttl_sec": ACTIVATION_CODE_TTL_SEC,
        "key_id": license_key_id() if Ed25519PrivateKey is not None else "",
    }


def create_activation_code(user_id: int) -> dict:
    now_dt = utc_now_dt()
    now = dt_to_iso(now_dt)
    expires_at = dt_to_iso(now_dt + timedelta(seconds=ACTIVATION_CODE_TTL_SEC))
    with db_tx() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise LicenseError("user_not_found", "Пользователь не найден", 404)
        if not is_paid_active(user["paid_until"]):
            raise LicenseError(
                "payment_required",
                "Сначала оплатите доступ USDT BEP20 — код активации выдаётся при активной оплате.",
                403,
            )
        active = get_active_installation(conn, user_id)
        if active:
            raise LicenseError(
                "installation_already_bound",
                "К аккаунту уже привязана установка. Отвяжите её в кабинете, чтобы активировать другую.",
                409,
            )
        conn.execute(
            "UPDATE activation_codes SET revoked_at = ? "
            "WHERE user_id = ? AND used_at IS NULL AND revoked_at IS NULL",
            (now, user_id),
        )
        code = ""
        for _ in range(8):
            candidate = generate_activation_code()
            code_hash = activation_code_hash(candidate)
            exists = conn.execute(
                "SELECT id FROM activation_codes WHERE code_hash = ?", (code_hash,)
            ).fetchone()
            if not exists:
                code = candidate
                break
        if not code:
            raise LicenseError("code_generation_failed", "Не удалось создать код активации", 500)
        code_hash = activation_code_hash(code)
        conn.execute(
            """INSERT INTO activation_codes
               (user_id, code_hash, code_hint, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, code_hash, code[-4:], now, expires_at),
        )
        audit(conn, f"user:{user_id}", "activation_code_created", f"user:{user_id}",
              f"hint={code[-4:]} expires={expires_at}")
    return {
        "code": code,
        "expires_at": expires_at,
        "ttl_sec": ACTIVATION_CODE_TTL_SEC,
    }


def activate_installation(
    code: str,
    installation_id: str,
    device_name: str = "",
    app_version: str = "",
    ip: str = "",
) -> dict:
    installation_id = str(installation_id or "").strip()
    if not INSTALLATION_ID_RE.match(installation_id):
        raise LicenseError(
            "invalid_installation_id",
            "installation_id должен быть строкой 8–128 символов (буквы, цифры, . _ : -)",
            400,
        )
    normalized = normalize_activation_code(code)
    if len(normalized) < 8:
        raise LicenseError("invalid_code", "Введите корректный код активации", 400)
    code_hash = activation_code_hash(normalized)
    now = utc_now()
    now_dt = utc_now_dt()
    with db_tx() as conn:
        code_row = conn.execute(
            "SELECT * FROM activation_codes WHERE code_hash = ?", (code_hash,)
        ).fetchone()
        if not code_row:
            raise LicenseError("invalid_code", "Код активации не найден", 400)
        if code_row["revoked_at"] and not code_row["used_at"]:
            raise LicenseError("code_revoked", "Код активации отменён — получите новый в /pro", 400)
        idempotent_retry = bool(
            code_row["used_at"]
            and str(code_row["used_installation_id"] or "") == installation_id
        )
        if code_row["used_at"] and not idempotent_retry:
            raise LicenseError("code_used", "Код активации уже использован", 409)
        if not idempotent_retry:
            exp = parse_iso(code_row["expires_at"])
            if not exp or now_dt > exp:
                raise LicenseError(
                    "code_expired",
                    "Срок действия кода истёк — получите новый код в кабинете /pro",
                    400,
                )
        user = conn.execute(
            "SELECT * FROM users WHERE id = ?", (code_row["user_id"],)
        ).fetchone()
        if not user:
            raise LicenseError("user_not_found", "Пользователь не найден", 404)
        if not is_paid_active(user["paid_until"]):
            raise LicenseError(
                "payment_required",
                "Оплата доступа не активна. Продлите доступ в /pro и получите новый код.",
                403,
            )
        existing = conn.execute(
            "SELECT * FROM installations WHERE installation_id = ?", (installation_id,)
        ).fetchone()
        if existing and existing["status"] == "active" and int(existing["user_id"]) != int(user["id"]):
            raise LicenseError(
                "installation_conflict",
                "Эта установка уже привязана к другому Telegram-аккаунту.",
                409,
            )
        other_active = conn.execute(
            "SELECT * FROM installations WHERE user_id = ? AND status = 'active' "
            "AND installation_id != ?",
            (int(user["id"]), installation_id),
        ).fetchone()
        if other_active:
            raise LicenseError(
                "already_bound",
                "К этому Telegram-аккаунту уже привязана установка. "
                "Отвяжите её в кабинете /pro, затем активируйте новую.",
                409,
            )
        device = str(device_name or "").strip()[:120] or None
        version = str(app_version or "").strip()[:40] or None
        ip_s = str(ip or "").strip()[:100] or None
        if existing:
            conn.execute(
                """UPDATE installations
                   SET user_id = ?, device_name = ?, app_version = ?, status = 'active',
                       activated_at = ?, last_seen_at = ?, last_ip = ?,
                       updated_at = ?, revoked_at = NULL
                   WHERE id = ?""",
                (
                    int(user["id"]), device, version, now, now, ip_s,
                    now, int(existing["id"]),
                ),
            )
            inst_id = int(existing["id"])
        else:
            cur = conn.execute(
                """INSERT INTO installations
                   (user_id, installation_id, device_name, app_version, status,
                    activated_at, last_seen_at, last_ip, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)""",
                (
                    int(user["id"]), installation_id, device, version,
                    now, now, ip_s, now, now,
                ),
            )
            inst_id = int(cur.lastrowid)
        conn.execute(
            """UPDATE activation_codes
               SET used_at = COALESCE(used_at, ?), used_installation_id = ?,
                   revoked_at = NULL
               WHERE id = ?""",
            (now, installation_id, int(code_row["id"])),
        )
        audit(
            conn,
            f"user:{user['id']}",
            "license_activated",
            f"installation:{installation_id}",
            f"device={device or '-'} version={version or '-'} code_hint={code_row['code_hint'] or ''}",
        )
        token, payload = issue_license_token(user, installation_id, conn)
        inst_row = conn.execute(
            "SELECT * FROM installations WHERE id = ?", (inst_id,)
        ).fetchone()
        return {
            "ok": True,
            "token": token,
            "license": payload,
            "installation": serialize_installation(inst_row),
        }


def check_installation(
    installation_id: str,
    token: str,
    ip: str = "",
    app_version: str = "",
) -> dict:
    installation_id = str(installation_id or "").strip()
    if not INSTALLATION_ID_RE.match(installation_id):
        raise LicenseError("invalid_installation_id", "Некорректный installation_id", 400)
    payload = verify_license_token(token)
    if str(payload.get("installation_id")) != installation_id:
        raise LicenseError("invalid_token", "Токен лицензии не соответствует этой установке", 403)
    now = utc_now()
    ip_s = str(ip or "").strip()[:100] or None
    version = str(app_version or "").strip()[:40] or None
    with db_tx() as conn:
        inst = conn.execute(
            "SELECT * FROM installations WHERE installation_id = ?", (installation_id,)
        ).fetchone()
        if not inst:
            raise LicenseError(
                "installation_not_found",
                "Установка не найдена. Активируйте заново кодом из кабинета /pro.",
                403,
            )
        if inst["status"] != "active":
            raise LicenseError(
                "installation_revoked",
                "Установка отвязана в кабинете /pro. Активируйте заново новым кодом.",
                403,
            )
        user = conn.execute(
            "SELECT * FROM users WHERE id = ?", (int(inst["user_id"]),)
        ).fetchone()
        if not user:
            raise LicenseError("installation_revoked", "Аккаунт лицензии не найден", 403)
        if int(user["telegram_id"]) != int(payload.get("sub") or 0):
            raise LicenseError("invalid_token", "Токен принадлежит другому аккаунту", 403)
        if not is_paid_active(user["paid_until"]):
            raise LicenseError(
                "payment_required",
                "Оплата доступа истекла. Продлите доступ в /pro — лицензия обновится автоматически.",
                403,
            )
        if version:
            conn.execute(
                "UPDATE installations SET app_version = ?, updated_at = ? WHERE id = ?",
                (version, now, int(inst["id"])),
            )
        conn.execute(
            "UPDATE installations SET last_seen_at = ?, last_ip = ?, updated_at = ? WHERE id = ?",
            (now, ip_s, now, int(inst["id"])),
        )
        token2, payload2 = issue_license_token(user, installation_id, conn)
        inst_row = conn.execute(
            "SELECT * FROM installations WHERE id = ?", (int(inst["id"]),)
        ).fetchone()
        return {
            "ok": True,
            "token": token2,
            "license": payload2,
            "installation": serialize_installation(inst_row),
        }


def unbind_installation(user_id: int, actor: str = "user") -> bool:
    now = utc_now()
    with db_tx() as conn:
        active = get_active_installation(conn, user_id)
        if not active:
            return False
        conn.execute(
            "UPDATE installations SET status = 'revoked', revoked_at = ?, updated_at = ? WHERE id = ?",
            (now, now, int(active["id"])),
        )
        conn.execute(
            "UPDATE activation_codes SET revoked_at = ? "
            "WHERE user_id = ? AND used_at IS NULL AND revoked_at IS NULL",
            (now, user_id),
        )
        audit(
            conn,
            actor,
            "license_unbound",
            f"installation:{active['installation_id']}",
            f"user={user_id}",
        )
        return True


# ───────────────────────────── рекламные баннеры ─────────────────────────────


class BannerError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def kyiv_today() -> str:
    """День (YYYY-MM-DD) по Киеву."""
    return datetime.now(KYIV_TZ).strftime("%Y-%m-%d")


def _parse_image_info(data: bytes) -> tuple[str, int, int]:
    """Разобрать заголовок PNG/JPEG/WebP → (mime, width, height).

    Для lossy WebP размеры неизвестны: возвращаются (0, 0).
    """
    if len(data) < 12:
        raise ValueError("файл слишком мал")
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24:
            raise ValueError("некорректный PNG")
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        if w <= 0 or h <= 0:
            raise ValueError("некорректные размеры PNG")
        return "image/png", w, h
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                raise ValueError("битовая последовательность JPEG нарушена")
            marker = data[i + 1]
            if marker == 0xD9:
                break
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if i + 4 > len(data):
                raise ValueError("обрезанный JPEG")
            seglen = int.from_bytes(data[i + 2:i + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                if w <= 0 or h <= 0:
                    raise ValueError("некорректные размеры JPEG")
                return "image/jpeg", w, h
            i += 2 + seglen
        raise ValueError("JPEG без SOF")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        pos = 12
        dims = None
        while pos + 8 <= len(data):
            fourcc = data[pos:pos + 4]
            size = int.from_bytes(data[pos + 4:pos + 8], "little")
            body = data[pos + 8:pos + 8 + size]
            if fourcc == b"VP8X" and len(body) >= 10:
                dims = (
                    int.from_bytes(body[4:7], "little") + 1,
                    int.from_bytes(body[7:10], "little") + 1,
                )
            elif fourcc == b"VP8L" and len(body) >= 5 and body[0] == 0x2F:
                bits = int.from_bytes(body[1:5], "little")
                dims = ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
            elif fourcc == b"VP8 " and len(body) >= 10 and body[3:6] == b"\x9d\x01\x2a":
                w = int.from_bytes(body[6:8], "little") & 0x3FFF
                h = int.from_bytes(body[8:10], "little") & 0x3FFF
                if w > 0 and h > 0:
                    dims = (w, h)
            pos += 8 + size + (size & 1)
        if dims is None:
            raise ValueError("не удалось определить размеры WebP")
        return "image/webp", dims[0], dims[1]
    raise ValueError("неизвестный формат изображения")


BANNER_MIME_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
BANNER_EXT_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}


def _validate_banner_image_file(data: bytes, expected_size: tuple[int, int]) -> tuple[str, int, int]:
    mime, w, h = _parse_image_info(data)
    if (w, h) != (0, 0):
        if (w, h) != tuple(expected_size):
            raise BannerError(
                "invalid_image",
                f"Размер изображения {w}x{h}, ожидался {expected_size[0]}x{expected_size[1]}",
            )
    if mime not in BANNER_MIME_EXT:
        raise BannerError("invalid_image", "Недопустимый формат изображения")
    return mime, w, h


def validate_banner_link(link: str) -> str:
    link = str(link or "").strip()
    if not link:
        raise BannerError("invalid_link", "Укажите ссылку баннера.")
    if len(link) > BANNER_MAX_LINK_LEN:
        raise BannerError("invalid_link", f"Ссылка длиннее {BANNER_MAX_LINK_LEN} символов.")
    if not re.match(r"^https?://[^\s]+$", link):
        raise BannerError("invalid_link", "Ссылка должна начинаться с http:// или https://")
    return link


def _decode_image_data(spec: object) -> bytes:
    if not isinstance(spec, dict):
        raise BannerError("invalid_image", "Для изображения нужен объект с полем data (base64).")
    raw = spec.get("data")
    if not isinstance(raw, str) or not raw:
        raise BannerError("invalid_image", "Для изображения нужен base64 data.")
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True)
    except Exception:
        raise BannerError("invalid_image", "Некорректный base64.")


def get_banner_for_user(user_id: int, banner_id: int) -> sqlite3.Row | None:
    with db_conn() as conn:
        return conn.execute(
            "SELECT * FROM banners WHERE id=? AND user_id=? AND deleted_at IS NULL",
            (int(banner_id), int(user_id)),
        ).fetchone()


def list_banners_for_user(user_id: int) -> list[sqlite3.Row]:
    with db_conn() as conn:
        return conn.execute(
            "SELECT * FROM banners WHERE user_id=? AND deleted_at IS NULL ORDER BY id",
            (int(user_id),),
        ).fetchall()


def banner_stats_for(banner_id: int) -> dict:
    with db_conn() as conn:
        imp = conn.execute(
            "SELECT COALESCE(SUM(impressions),0) AS s FROM banner_stats_daily WHERE banner_id=?",
            (int(banner_id),),
        ).fetchone()["s"]
        cl = conn.execute(
            "SELECT COALESCE(SUM(clicks),0) AS s FROM banner_stats_daily WHERE banner_id=?",
            (int(banner_id),),
        ).fetchone()["s"]
        daily = conn.execute(
            "SELECT day, impressions, clicks FROM banner_stats_daily WHERE banner_id=? ORDER BY day",
            (int(banner_id),),
        ).fetchall()
    days = [
        {
            "day": str(r["day"]),
            "impressions": int(r["impressions"] or 0),
            "clicks": int(r["clicks"] or 0),
        }
        for r in daily
    ]
    today = kyiv_today()
    if not any(d["day"] == today for d in days):
        days.append({"day": today, "impressions": 0, "clicks": 0})
    days.sort(key=lambda d: d["day"])
    return {
        "impressions": int(imp or 0),
        "clicks": int(cl or 0),
        "daily": days,
    }


def banner_limit_for_days(days: int) -> int:
    """Лимит баннеров по сумме оплаченных дней активной Pro."""
    try:
        d = int(days or 0)
    except (TypeError, ValueError):
        d = 0
    if d >= 90:
        return 3
    if d >= 30:
        return 2
    if d >= 1:
        return 1
    return 0


def banner_history_days_for_user(conn: sqlite3.Connection, user_id: int) -> int:
    """Вся история оплат: инвойсы + подарки + начисленные вручную сутки."""
    base = paid_days_total_for_user(conn, int(user_id))
    row = conn.execute(
        "SELECT COALESCE(granted_days, 0) AS g FROM users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    extra = 0
    if row is not None:
        try:
            extra = max(0, int(row["g"] or 0))
        except (TypeError, ValueError, IndexError):
            extra = 0
    return base + extra


def banner_limit_for_user(conn: sqlite3.Connection, user_id: int) -> int:
    row = conn.execute(
        "SELECT paid_until FROM users WHERE id = ?", (int(user_id),)
    ).fetchone()
    if not row or not is_paid_active(row["paid_until"]):
        return 0
    days = banner_history_days_for_user(conn, int(user_id))
    return max(1, banner_limit_for_days(days))


def _banner_image_dict(file_name, mime, width, height, size) -> dict:
    return {
        "file": str(file_name or ""),
        "mime": str(mime or ""),
        "width": int(width or 0),
        "height": int(height or 0),
        "bytes": int(size or 0),
    }


def _approved_version(row: sqlite3.Row) -> dict | None:
    if not row["approved_at"] or not row["pc_file"] or not row["mobile_file"] or not row["link_url"]:
        return None
    return {
        "link_url": row["link_url"],
        "pc": _banner_image_dict(
            row["pc_file"], row["pc_mime"], row["pc_width"], row["pc_height"], row["pc_bytes"]
        ),
        "mobile": _banner_image_dict(
            row["mobile_file"], row["mobile_mime"], row["mobile_width"], row["mobile_height"], row["mobile_bytes"]
        ),
    }


def _draft_version(row: sqlite3.Row) -> dict | None:
    keys = set(row.keys())
    if "draft_pc_file" not in keys:
        return None
    if not row["draft_link_url"] or not row["draft_pc_file"] or not row["draft_mobile_file"]:
        return None
    return {
        "link_url": row["draft_link_url"],
        "pc": _banner_image_dict(
            row["draft_pc_file"], row["draft_pc_mime"], row["draft_pc_width"],
            row["draft_pc_height"], row["draft_pc_bytes"]
        ),
        "mobile": _banner_image_dict(
            row["draft_mobile_file"], row["draft_mobile_mime"], row["draft_mobile_width"],
            row["draft_mobile_height"], row["draft_mobile_bytes"]
        ),
    }


def _banner_fields(row: sqlite3.Row) -> dict:
    status = row["status"] or "approved"
    approved = _approved_version(row)
    draft = _draft_version(row) if status in ("pending", "rejected") else None
    effective = draft or approved
    if effective is None:
        effective = {
            "link_url": row["link_url"] or "",
            "pc": _banner_image_dict(
                row["pc_file"], row["pc_mime"], row["pc_width"], row["pc_height"], row["pc_bytes"]
            ),
            "mobile": _banner_image_dict(
                row["mobile_file"], row["mobile_mime"], row["mobile_width"],
                row["mobile_height"], row["mobile_bytes"]
            ),
        }
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "link_url": effective["link_url"],
        "pc": effective["pc"],
        "mobile": effective["mobile"],
        "status": status,
        "rejection_reason": row["rejection_reason"],
        "has_approved": approved is not None,
        "approved": approved if (draft is not None and approved is not None) else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_change_at": row["last_change_at"] or row["created_at"],
        "approved_at": row["approved_at"],
        "rules_accepted_at": row["rules_accepted_at"],
        "version": int(row["version"] or 1),
    }


def serialize_public_banner(row: sqlite3.Row) -> dict:
    approved = _approved_version(row)
    if approved is None:
        return {}
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "link_url": approved["link_url"],
        "pc": approved["pc"],
        "mobile": approved["mobile"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "approved_at": row["approved_at"],
    }


def serialize_banner(row: sqlite3.Row, *, with_stats: bool = True) -> dict:
    data = _banner_fields(row)
    if with_stats:
        data["stats"] = banner_stats_for(int(row["id"]))
    return data


def serialize_admin_banner(row: sqlite3.Row, owner: sqlite3.Row | None = None) -> dict:
    data = _banner_fields(row)
    if owner is not None:
        owner_active = is_paid_active(owner["paid_until"])
        data["owner"] = {
            "id": int(owner["id"]),
            "telegram_id": int(owner["telegram_id"]),
            "username": owner["username"],
            "first_name": owner["first_name"],
            "last_name": owner["last_name"],
            "paid_until": owner["paid_until"],
            "active": owner_active,
            "days_left": days_left(owner["paid_until"]) if owner_active else 0,
        }
    data["deleted_at"] = row["deleted_at"]
    data["reviewed_at"] = row["reviewed_at"]
    return data


def get_active_paid_banner(banner_id: int) -> sqlite3.Row | None:
    """Публично показанный баннер (одобрен, активная Pro, в пределах лимита)."""
    for row in list_public_banners():
        if int(row["id"]) == int(banner_id):
            return row
    return None


def list_public_banners() -> list[sqlite3.Row]:
    """Одобренные баннеры активных Pro: не больше лимита на пользователя (самые новые)."""
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT b.*, u.paid_until AS _owner_paid_until FROM banners b "
            "JOIN users u ON u.id = b.user_id "
            "WHERE b.deleted_at IS NULL AND b.approved_at IS NOT NULL "
            "AND b.link_url <> '' AND b.pc_file <> '' AND b.mobile_file <> '' "
            "ORDER BY COALESCE(b.approved_at, b.created_at) DESC, b.id DESC"
        ).fetchall()
        limits: dict[int, int] = {}
        taken: dict[int, int] = {}
        selected: list[sqlite3.Row] = []
        for r in rows:
            if not is_paid_active(r["_owner_paid_until"]):
                continue
            uid = int(r["user_id"])
            if uid not in limits:
                limits[uid] = banner_limit_for_user(conn, uid)
            lim = limits[uid]
            if lim <= 0:
                continue
            if taken.get(uid, 0) >= lim:
                continue
            taken[uid] = taken.get(uid, 0) + 1
            selected.append(r)
    selected.sort(key=lambda r: (str(r["created_at"] or ""), int(r["id"])))
    return selected


def _banner_allowed_files(row: sqlite3.Row, *, public_only: bool) -> set[str]:
    files = {str(row["pc_file"] or ""), str(row["mobile_file"] or "")}
    if not public_only:
        try:
            files.add(str(row["draft_pc_file"] or ""))
            files.add(str(row["draft_mobile_file"] or ""))
        except (IndexError, KeyError):
            pass
    return {f for f in files if f}


def _save_banner_file(name: str, data: bytes) -> None:
    path = os.path.join(BANNERS_DIR, name)
    with open(path, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def _parse_rules_accepted(value) -> bool:
    if value is True:
        return True
    if isinstance(value, int) and not isinstance(value, bool) and value == 1:
        return True
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes"):
        return True
    return False


def _decode_validated_banner_image(spec: object, kind: str) -> dict:
    label = "ПК-изображение" if kind == "pc" else "Телефонное изображение"
    expected = BANNER_PC_SIZE if kind == "pc" else BANNER_MOBILE_SIZE
    max_bytes = BANNER_PC_MAX_BYTES if kind == "pc" else BANNER_MOBILE_MAX_BYTES
    data = _decode_image_data(spec)
    if len(data) > max_bytes:
        mb = max_bytes // (1024 * 1024)
        raise BannerError("image_too_large", f"{label} больше {max_bytes} байт ({mb} МБ).")
    mime, w, h = _validate_banner_image_file(data, expected)
    hint = str(spec.get("mime") or "") if isinstance(spec, dict) else ""
    if hint and hint != mime:
        raise BannerError("invalid_image", "MIME не совпадает с содержимым файла.")
    return {"data": data, "mime": mime, "width": w, "height": h, "bytes": len(data)}


def _read_banner_file_bytes(name: str) -> bytes | None:
    if not name or os.path.basename(name) != name:
        return None
    full = os.path.join(BANNERS_DIR, name)
    try:
        with open(full, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _base_banner_version(row: sqlite3.Row) -> dict | None:
    """Версия, от которой считается изменение: черновик (pending/rejected) либо одобренная."""
    status = row["status"] or "approved"
    if status in ("pending", "rejected"):
        draft = _draft_version(row)
        if draft is not None:
            return draft
    approved = _approved_version(row)
    if approved is not None:
        return approved
    if row["link_url"] or row["pc_file"] or row["mobile_file"]:
        return {
            "link_url": row["link_url"] or "",
            "pc": _banner_image_dict(
                row["pc_file"], row["pc_mime"], row["pc_width"], row["pc_height"], row["pc_bytes"]
            ),
            "mobile": _banner_image_dict(
                row["mobile_file"], row["mobile_mime"], row["mobile_width"],
                row["mobile_height"], row["mobile_bytes"]
            ),
        }
    return None


def create_banner(
    user_id: int,
    link: str,
    pc_spec: object,
    mobile_spec: object,
    *,
    rules_accepted=False,
) -> sqlite3.Row:
    if not _parse_rules_accepted(rules_accepted):
        raise BannerError(
            "rules_required",
            "Подтвердите согласие с правилами размещения баннеров.",
            400,
        )
    link = validate_banner_link(link)
    pc = _decode_validated_banner_image(pc_spec, "pc")
    mobile = _decode_validated_banner_image(mobile_spec, "mobile")
    now_dt = utc_now_dt()
    now = dt_to_iso(now_dt)
    with db_tx() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        if not user:
            raise BannerError("user_not_found", "Пользователь не найден", 404)
        if not is_paid_active(user["paid_until"]):
            raise BannerError(
                "payment_required", "Оплата доступа истекла. Продлите доступ в /pro.", 403
            )
        limit = banner_limit_for_user(conn, int(user_id))
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM banners WHERE user_id=? AND deleted_at IS NULL",
            (int(user_id),),
        ).fetchone()["c"]
        if int(cnt) >= int(limit):
            raise BannerError(
                "limit_reached",
                f"Лимит баннеров для вашей PRO — {int(limit)} "
                "(1–29 оплаченных дней: 1, 30–89: 2, от 90: 3).",
                409,
            )
        # Удаление + новая загрузка не обходят правило замены раз в 24 часа.
        deleted_rows = conn.execute(
            "SELECT id, deleted_at FROM banners "
            "WHERE user_id=? AND deleted_at IS NOT NULL",
            (int(user_id),),
        ).fetchall()
        for del_row in deleted_rows:
            del_dt = parse_iso(del_row["deleted_at"])
            if del_dt and (now_dt - del_dt).total_seconds() < BANNER_REPLACE_COOLDOWN_SEC:
                avail = dt_to_iso(
                    del_dt + timedelta(seconds=BANNER_REPLACE_COOLDOWN_SEC)
                )
                raise BannerError(
                    "cooldown",
                    "Удалённый баннер нельзя заменить новым раньше чем через 24 часа. "
                    f"Следующая загрузка доступна: {avail}.",
                    429,
                )
        inst = get_active_installation(conn, int(user_id))
        inst_id = inst["installation_id"] if inst else ""
        cols = (
            "user_id, installation_id, link_url, pc_file, pc_mime, pc_width, pc_height, "
            "pc_bytes, mobile_file, mobile_mime, mobile_width, mobile_height, mobile_bytes, "
            "status, rejection_reason, rules_accepted_at, last_change_at, approved_at, version, "
            "draft_link_url, draft_pc_file, draft_pc_mime, draft_pc_width, draft_pc_height, "
            "draft_pc_bytes, draft_mobile_file, draft_mobile_mime, draft_mobile_width, "
            "draft_mobile_height, draft_mobile_bytes, created_at, updated_at"
        )
        params = (
            int(user_id), inst_id, "", "", "", 0, 0, 0, "", "", 0, 0, 0,
            "pending", None, now, now, None, 1,
            link, "", pc["mime"], pc["width"], pc["height"], pc["bytes"],
            "", mobile["mime"], mobile["width"], mobile["height"], mobile["bytes"],
            now, now,
        )
        placeholders = ",".join("?" for _ in params)
        cur = conn.execute(
            f"INSERT INTO banners ({cols}) VALUES ({placeholders})", params
        )
        bid = int(cur.lastrowid)
        pc_name = f"banner_{bid}_v1_pc{BANNER_MIME_EXT[pc['mime']]}"
        mobile_name = f"banner_{bid}_v1_mobile{BANNER_MIME_EXT[mobile['mime']]}"
        _save_banner_file(pc_name, pc["data"])
        _save_banner_file(mobile_name, mobile["data"])
        conn.execute(
            "UPDATE banners SET draft_pc_file=?, draft_mobile_file=? WHERE id=?",
            (pc_name, mobile_name, bid),
        )
        audit(
            conn, "user", "banner_created", f"banner:{bid}",
            f"user={int(user_id)} version=1 rules_accepted_at={now}",
        )
    result = get_banner_for_user(int(user_id), bid)
    if not result:
        raise LookupError("banner_not_found")
    return result


def update_banner(
    user_id: int,
    banner_id: int,
    link: str | None,
    pc_spec: object | None = None,
    mobile_spec: object | None = None,
    *,
    rules_accepted=False,
) -> sqlite3.Row:
    if not _parse_rules_accepted(rules_accepted):
        raise BannerError(
            "rules_required",
            "Подтвердите согласие с правилами размещения баннеров.",
            400,
        )
    new_pc = _decode_validated_banner_image(pc_spec, "pc") if pc_spec is not None else None
    new_mobile = (
        _decode_validated_banner_image(mobile_spec, "mobile")
        if mobile_spec is not None
        else None
    )
    now_dt = utc_now_dt()
    now = dt_to_iso(now_dt)
    with db_tx() as conn:
        row = conn.execute(
            "SELECT * FROM banners WHERE id=? AND user_id=? AND deleted_at IS NULL",
            (int(banner_id), int(user_id)),
        ).fetchone()
        if not row:
            raise LookupError("banner_not_found")
        status = row["status"] or "approved"
        if status != "rejected":
            last_dt = parse_iso(row["last_change_at"] or row["created_at"])
            if last_dt:
                elapsed = (now_dt - last_dt).total_seconds()
                if elapsed < BANNER_REPLACE_COOLDOWN_SEC:
                    avail = dt_to_iso(
                        last_dt + timedelta(seconds=BANNER_REPLACE_COOLDOWN_SEC)
                    )
                    raise BannerError(
                        "cooldown",
                        "Заменять баннер можно не чаще 1 раза в 24 часа. "
                        f"Следующая замена доступна: {avail}.",
                        429,
                    )
        base = _base_banner_version(row)
        if base is None:
            raise BannerError("banner_empty", "У баннера нет сохранённой версии.", 409)
        base_link = base["link_url"]
        eff_link = base_link if link is None else validate_banner_link(link)

        def resolve_image(kind: str, incoming: dict | None, base_img: dict) -> tuple[dict, bool]:
            if incoming is None:
                return base_img, False
            old_bytes = _read_banner_file_bytes(base_img["file"])
            if old_bytes is not None and old_bytes == incoming["data"]:
                return base_img, False
            return {
                "file": "",
                "mime": incoming["mime"],
                "width": incoming["width"],
                "height": incoming["height"],
                "bytes": incoming["bytes"],
                "_data": incoming["data"],
            }, True

        pc_resolved, pc_changed = resolve_image("pc", new_pc, base["pc"])
        mobile_resolved, mobile_changed = resolve_image("mobile", new_mobile, base["mobile"])
        link_changed = eff_link != base_link
        if not (link_changed or pc_changed or mobile_changed) and status != "rejected":
            raise BannerError(
                "no_changes",
                "Изменений нет: измените ссылку или изображение.",
                400,
            )
        version = int(row["version"] or 1) + 1
        if pc_changed:
            pc_file = f"banner_{int(banner_id)}_v{version}_pc{BANNER_MIME_EXT[pc_resolved['mime']]}"
            pc_resolved["file"] = pc_file
            _save_banner_file(pc_file, pc_resolved.pop("_data"))
        else:
            pc_resolved = dict(pc_resolved)
            pc_file = pc_resolved["file"]
        if mobile_changed:
            mobile_file = (
                f"banner_{int(banner_id)}_v{version}_mobile"
                f"{BANNER_MIME_EXT[mobile_resolved['mime']]}"
            )
            mobile_resolved["file"] = mobile_file
            _save_banner_file(mobile_file, mobile_resolved.pop("_data"))
        else:
            mobile_resolved = dict(mobile_resolved)
            mobile_file = mobile_resolved["file"]
        conn.execute(
            """UPDATE banners SET
                 status='pending', rejection_reason=NULL, reviewed_at=NULL,
                 rules_accepted_at=?, last_change_at=?, updated_at=?, version=?,
                 draft_link_url=?, draft_pc_file=?, draft_pc_mime=?, draft_pc_width=?,
                 draft_pc_height=?, draft_pc_bytes=?,
                 draft_mobile_file=?, draft_mobile_mime=?, draft_mobile_width=?,
                 draft_mobile_height=?, draft_mobile_bytes=?
               WHERE id=?""",
            (
                now, now, now, version,
                eff_link, pc_file, pc_resolved["mime"], pc_resolved["width"],
                pc_resolved["height"], pc_resolved["bytes"],
                mobile_file, mobile_resolved["mime"], mobile_resolved["width"],
                mobile_resolved["height"], mobile_resolved["bytes"],
                int(banner_id),
            ),
        )
        audit(
            conn, "user", "banner_updated", f"banner:{int(banner_id)}",
            f"user={int(user_id)} version={version} status_was={status}",
        )
    result = get_banner_for_user(int(user_id), int(banner_id))
    if not result:
        raise LookupError("banner_not_found")
    return result


def update_banner_link(user_id: int, banner_id: int, link: str, *, rules_accepted=False) -> sqlite3.Row:
    """Совместимая обёртка: изменить только ссылку (через модерацию)."""
    return update_banner(
        user_id, banner_id, link, None, None, rules_accepted=rules_accepted
    )


def admin_list_banners() -> list[dict]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT b.* FROM banners b WHERE b.deleted_at IS NULL "
            "ORDER BY CASE COALESCE(b.status,'approved') "
            "WHEN 'pending' THEN 0 WHEN 'rejected' THEN 1 ELSE 2 END, "
            "COALESCE(b.last_change_at, b.created_at) DESC, b.id DESC"
        ).fetchall()
        owners: dict[int, sqlite3.Row | None] = {}
        result = []
        for r in rows:
            uid = int(r["user_id"])
            if uid not in owners:
                owners[uid] = conn.execute(
                    "SELECT * FROM users WHERE id=?", (uid,)
                ).fetchone()
            result.append(serialize_admin_banner(r, owners[uid]))
        return result


def admin_approve_banner(banner_id: int) -> sqlite3.Row:
    now = utc_now()
    with db_tx() as conn:
        row = conn.execute(
            "SELECT * FROM banners WHERE id=? AND deleted_at IS NULL",
            (int(banner_id),),
        ).fetchone()
        if not row:
            raise LookupError("banner_not_found")
        if _draft_version(row) is None:
            raise BannerError("nothing_to_approve", "Нет версии баннера на проверке.", 409)
        status = row["status"] or "approved"
        if status not in ("pending", "rejected"):
            raise BannerError("not_pending", "Баннер не находится на проверке.", 409)
        conn.execute(
            """UPDATE banners SET
                 link_url=?, pc_file=?, pc_mime=?, pc_width=?, pc_height=?, pc_bytes=?,
                 mobile_file=?, mobile_mime=?, mobile_width=?, mobile_height=?, mobile_bytes=?,
                 status='approved', rejection_reason=NULL, approved_at=?, reviewed_at=?,
                 updated_at=?,
                 draft_link_url=NULL, draft_pc_file=NULL, draft_pc_mime=NULL,
                 draft_pc_width=0, draft_pc_height=0, draft_pc_bytes=0,
                 draft_mobile_file=NULL, draft_mobile_mime=NULL, draft_mobile_width=0,
                 draft_mobile_height=0, draft_mobile_bytes=0
               WHERE id=?""",
            (
                row["draft_link_url"], row["draft_pc_file"], row["draft_pc_mime"],
                row["draft_pc_width"], row["draft_pc_height"], row["draft_pc_bytes"],
                row["draft_mobile_file"], row["draft_mobile_mime"],
                row["draft_mobile_width"], row["draft_mobile_height"],
                row["draft_mobile_bytes"], now, now, now, int(banner_id),
            ),
        )
        audit(
            conn, "admin", "banner_approved", f"banner:{int(banner_id)}",
            f"user={row['user_id']} version={row['version']}",
        )
        updated = conn.execute(
            "SELECT * FROM banners WHERE id=?", (int(banner_id),)
        ).fetchone()
    return updated


def admin_reject_banner(banner_id: int, reason: str) -> sqlite3.Row:
    reason = str(reason or "").strip()
    if not reason:
        raise BannerError("reason_required", "Укажите причину отклонения баннера.", 400)
    reason = reason[:1000]
    now = utc_now()
    with db_tx() as conn:
        row = conn.execute(
            "SELECT * FROM banners WHERE id=? AND deleted_at IS NULL",
            (int(banner_id),),
        ).fetchone()
        if not row:
            raise LookupError("banner_not_found")
        if _draft_version(row) is None:
            raise BannerError("nothing_to_reject", "Нет версии баннера на проверке.", 409)
        if (row["status"] or "") != "pending":
            raise BannerError("not_pending", "Баннер не находится на проверке.", 409)
        conn.execute(
            "UPDATE banners SET status='rejected', rejection_reason=?, "
            "reviewed_at=?, updated_at=? WHERE id=?",
            (reason, now, now, int(banner_id)),
        )
        audit(
            conn, "admin", "banner_rejected", f"banner:{int(banner_id)}",
            f"user={row['user_id']} reason={reason}",
        )
        updated = conn.execute(
            "SELECT * FROM banners WHERE id=?", (int(banner_id),)
        ).fetchone()
    return updated


def admin_delete_banner(
    banner_id: int,
    *,
    reason: str = "",
    compensate_days: int = 0,
) -> dict:
    try:
        comp = int(compensate_days or 0)
    except (TypeError, ValueError):
        raise BannerError(
            "invalid_compensate_days", "Некорректное число дней продления.", 400
        )
    if comp < 0 or comp > 3650:
        raise BannerError(
            "invalid_compensate_days", "Число дней продления — от 0 до 3650.", 400
        )
    now = utc_now()
    with db_tx() as conn:
        row = conn.execute(
            "SELECT * FROM banners WHERE id=? AND deleted_at IS NULL",
            (int(banner_id),),
        ).fetchone()
        if not row:
            raise LookupError("banner_not_found")
        conn.execute(
            "UPDATE banners SET deleted_at=?, updated_at=? WHERE id=?",
            (now, now, int(banner_id)),
        )
        audit(
            conn, "admin", "banner_deleted", f"banner:{int(banner_id)}",
            f"user={row['user_id']} compensate_days={comp} "
            f"{str(reason or '').strip()}".strip(),
        )
        user_obj = None
        if comp > 0:
            user = conn.execute(
                "SELECT * FROM users WHERE id=?", (int(row["user_id"]),)
            ).fetchone()
            if not user:
                raise BannerError("user_not_found", "Владелец баннера не найден.", 404)
            new_until = compute_paid_until(user["paid_until"], comp)
            conn.execute(
                "UPDATE users SET paid_until=?, "
                "granted_days=COALESCE(granted_days,0)+?, updated_at=? WHERE id=?",
                (new_until, comp, now, int(user["id"])),
            )
            audit(
                conn, "admin", "banner_delete_compensation", f"user:{user['id']}",
                f"banner={int(banner_id)} days={comp} new_until={new_until} "
                f"{str(reason or '').strip()}".strip(),
            )
            user_row = conn.execute(
                "SELECT * FROM users WHERE id=?", (int(user["id"]),)
            ).fetchone()
            user_obj = serialize_user(user_row, conn)
        return {
            "id": int(banner_id),
            "deleted": True,
            "compensate_days": comp,
            "user": user_obj,
        }


def delete_banner(user_id: int, banner_id: int) -> bool:
    now = utc_now()
    with db_tx() as conn:
        cur = conn.execute(
            "UPDATE banners SET deleted_at=?, updated_at=? "
            "WHERE id=? AND user_id=? AND deleted_at IS NULL",
            (now, now, int(banner_id), int(user_id)),
        )
        if cur.rowcount > 0:
            audit(
                conn, "user", "banner_deleted", f"banner:{int(banner_id)}",
                f"user={int(user_id)}",
            )
            return True
        return False


def record_banner_impression(banner_id: int, user_id: int) -> None:
    with db_tx() as conn:
        row = conn.execute(
            "SELECT id FROM banners WHERE id=? AND user_id=? AND deleted_at IS NULL",
            (int(banner_id), int(user_id)),
        ).fetchone()
        if not row:
            raise LookupError("banner_not_found")
        conn.execute(
            "INSERT INTO banner_stats_daily (banner_id, day, impressions, clicks) VALUES (?,?,1,0) "
            "ON CONFLICT(banner_id, day) DO UPDATE SET impressions = impressions + 1",
            (int(banner_id), kyiv_today()),
        )


def record_banner_click(banner_id: int, user_id: int) -> None:
    with db_tx() as conn:
        row = conn.execute(
            "SELECT id FROM banners WHERE id=? AND user_id=? AND deleted_at IS NULL",
            (int(banner_id), int(user_id)),
        ).fetchone()
        if not row:
            raise LookupError("banner_not_found")
        conn.execute(
            "INSERT INTO banner_stats_daily (banner_id, day, impressions, clicks) VALUES (?,?,0,1) "
            "ON CONFLICT(banner_id, day) DO UPDATE SET clicks = clicks + 1",
            (int(banner_id), kyiv_today()),
        )

# ───────────────────────────── пользователи / сессии ─────────────────────────────


def serialize_user(row: sqlite3.Row, conn: sqlite3.Connection | None = None) -> dict:
    paid_until = row["paid_until"]
    active = is_paid_active(paid_until)
    data = {
        "id": int(row["id"]),
        "telegram_id": int(row["telegram_id"]),
        "username": row["username"],
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "status": row["status"],
        "paid_until": paid_until,
        "active": active,
        "days_left": days_left(paid_until) if active else 0,
        "created_at": row["created_at"],
    }
    if conn is not None:
        data["gift_usd"] = gift_amount_for_user(conn, int(row["id"]))
        data["paid_days_total"] = paid_days_total_for_user(conn, int(row["id"]))
    return data


def upsert_telegram_user(payload: dict) -> dict:
    telegram_id = int(payload["id"])
    username = (payload.get("username") or "").strip() or None
    first_name = (payload.get("first_name") or "").strip() or None
    last_name = (payload.get("last_name") or "").strip() or None
    photo_url = (payload.get("photo_url") or "").strip() or None
    now = utc_now()
    with db_tx() as conn:
        existing = conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE users
                   SET username = COALESCE(?, username),
                       first_name = COALESCE(?, first_name),
                       last_name = COALESCE(?, last_name),
                       photo_url = COALESCE(?, photo_url),
                       updated_at = ?
                   WHERE id = ?""",
                (username, first_name, last_name, photo_url, now, existing["id"]),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (existing["id"],)).fetchone()
        else:
            cur = conn.execute(
                """INSERT INTO users
                   (telegram_id, username, first_name, last_name, photo_url, status,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (telegram_id, username, first_name, last_name, photo_url, now, now),
            )
            audit(conn, "telegram", "user_created", f"user:{cur.lastrowid}", f"tg={telegram_id}")
            row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    return serialize_user(row)


def session_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: int, user_agent: str = "", ip: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = utc_now_dt()
    with db_tx() as conn:
        conn.execute(
            """INSERT INTO sessions(token_hash, user_id, created_at, expires_at, last_seen_at,
                                    user_agent, ip)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                session_hash(token),
                user_id,
                dt_to_iso(now),
                dt_to_iso(now + timedelta(days=SESSION_TTL_DAYS)),
                dt_to_iso(now),
                user_agent[:300],
                ip[:100],
            ),
        )
    return token


def get_session_user(token: str) -> sqlite3.Row | None:
    if not token:
        return None
    h = session_hash(token)
    now = utc_now()
    with db_conn() as conn:
        sess = conn.execute(
            "SELECT * FROM sessions WHERE token_hash = ?", (h,)
        ).fetchone()
        if not sess:
            return None
        if sess["expires_at"] <= now:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (h,))
            return None
        conn.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (now, h)
        )
        return conn.execute("SELECT * FROM users WHERE id = ?", (sess["user_id"],)).fetchone()


def delete_session(token: str) -> None:
    if not token:
        return
    with db_tx() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (session_hash(token),))


# ───────────────────────────── инвойсы ─────────────────────────────


def effective_invoice_status(row: sqlite3.Row, now: datetime | None = None) -> str:
    status = row["status"]
    if status != "pending":
        return status
    now = now or utc_now_dt()
    exp = parse_iso(row["expires_at"])
    if exp and now > exp:
        return "expired"
    return "pending"


def serialize_invoice(row: sqlite3.Row, now: datetime | None = None) -> dict:
    now = now or utc_now_dt()
    status = effective_invoice_status(row, now)
    return {
        "id": int(row["id"]),
        "days": int(row["days"]),
        "amount": row["amount_display"],
        "amount_display": row["amount_display"],
        "amount_units": row["amount_units"],
        "status": status,
        "wallet_address": row["wallet_address"] or WALLET_ADDRESS,
        "network": "BEP20 (BNB Smart Chain)",
        "usdt_contract": USDT_CONTRACT,
        "chain_id": CHAIN_ID,
        "tx_hash": row["tx_hash"],
        "confirmations": row["confirmations"],
        "required_confirmations": CONFIRMATIONS,
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "paid_at": row["paid_at"],
        "credited_days": row["credited_days"],
        "credited_until": row["credited_until"],
    }


def expire_stale_invoices(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    now = now or utc_now_dt()
    cutoff = dt_to_iso(now - timedelta(seconds=MATCH_GRACE_SEC))
    cur = conn.execute(
        "UPDATE invoices SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?",
        (cutoff,),
    )
    return cur.rowcount


def get_chain_head(force: bool = False) -> int | None:
    with _head_cache_lock:
        cached = _head_cache["block"]
        age = time.time() - _head_cache["ts"]
        if not force and cached is not None and age < 30:
            return int(cached)
    try:
        # короткий таймаут, чтобы создание инвойса не ждало RPC
        result = rpc_call("eth_blockNumber", [], timeout=5)
        head = int(str(result), 16)
        with _head_cache_lock:
            _head_cache["block"] = head
            _head_cache["ts"] = time.time()
        return head
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] chain head unavailable: {exc}", flush=True)
        return None


def create_invoice(user_id: int, days: int) -> dict:
    if not wallet_configured():
        raise RuntimeError("wallet_not_configured")
    now_dt = utc_now_dt()
    now = dt_to_iso(now_dt)
    expires_at = dt_to_iso(now_dt + timedelta(seconds=INVOICE_TTL_SEC))
    base_units = days * USDT_SCALE
    created_block = None if DISABLE_WORKER else get_chain_head()

    with db_tx() as conn:
        expire_stale_invoices(conn, now_dt)
        used = {
            r["amount_units"]
            for r in conn.execute(
                "SELECT amount_units FROM invoices WHERE status = 'pending'"
            ).fetchall()
        }
        # Не переиспользуем сумму и в пределах суток после создания —
        # чтобы поздний платёж не спутался с новым инвойсом.
        since = dt_to_iso(now_dt - timedelta(days=1))
        used.update(
            r["amount_units"]
            for r in conn.execute(
                "SELECT amount_units FROM invoices WHERE created_at >= ?", (since,)
            ).fetchall()
        )
        chosen_units = None
        chosen_suffix = None
        candidates = list(range(1, 1000))
        secrets.SystemRandom().shuffle(candidates)
        for suffix in candidates:
            units = base_units + suffix * (10 ** 15)  # 3 знака после запятой
            if str(units) not in used:
                chosen_units = str(units)
                chosen_suffix = suffix
                break
        if chosen_suffix is None:
            raise RuntimeError("no_unique_amount")
        amount_display = f"{days}.{chosen_suffix:03d}"
        cur = conn.execute(
            """INSERT INTO invoices
               (user_id, days, amount_units, amount_display, status, wallet_address,
                created_block, created_at, expires_at)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
            (
                user_id,
                days,
                chosen_units,
                amount_display,
                WALLET_ADDRESS,
                created_block,
                now,
                expires_at,
            ),
        )
        invoice_id = int(cur.lastrowid)
        audit(
            conn,
            f"user:{user_id}",
            "invoice_created",
            f"invoice:{invoice_id}",
            f"days={days} amount={amount_display}",
        )
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return serialize_invoice(row, now_dt)


def get_invoice_for_user(invoice_id: int, user_id: int) -> dict | None:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM invoices WHERE id = ? AND user_id = ?", (invoice_id, user_id)
        ).fetchone()
        if not row:
            return None
        return serialize_invoice(row)


def list_invoices_for_user(user_id: int, limit: int = 50) -> list[dict]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
        now = utc_now_dt()
        return [serialize_invoice(r, now) for r in rows]


def cancel_invoice(invoice_id: int, user_id: int) -> bool:
    with db_tx() as conn:
        cur = conn.execute(
            """UPDATE invoices SET status = 'cancelled'
               WHERE id = ? AND user_id = ? AND status = 'pending'""",
            (invoice_id, user_id),
        )
        return cur.rowcount > 0


def credit_invoice_row(
    conn: sqlite3.Connection,
    invoice_row: sqlite3.Row,
    *,
    tx_hash: str | None = None,
    block_number: int | None = None,
    confirmations: int | None = None,
    actor: str = "bsc",
    note: str = "",
) -> dict:
    """Начислить сутки по инвойсу. Вызывать внутри транзакции."""
    if invoice_row["status"] == "paid":
        raise RuntimeError("already_paid")
    if invoice_row["status"] == "cancelled":
        raise RuntimeError("cancelled")
    now = utc_now()
    user = conn.execute(
        "SELECT * FROM users WHERE id = ?", (invoice_row["user_id"],)
    ).fetchone()
    if not user:
        raise RuntimeError("user_not_found")
    if tx_hash:
        tx_hash = tx_hash.lower()
        other = conn.execute(
            "SELECT id FROM invoices WHERE lower(tx_hash) = ? AND id != ?",
            (tx_hash, invoice_row["id"]),
        ).fetchone()
        if other:
            raise RuntimeError("duplicate_tx")
        transfer_other = conn.execute(
            "SELECT invoice_id FROM transfers WHERE lower(tx_hash) = ? AND invoice_id IS NOT NULL AND invoice_id != ?",
            (tx_hash, invoice_row["id"]),
        ).fetchone()
        if transfer_other:
            raise RuntimeError("duplicate_tx")
    days = int(invoice_row["days"])
    new_until = compute_paid_until(user["paid_until"], days)
    conn.execute(
        """UPDATE invoices
           SET status = 'paid', tx_hash = ?, block_number = ?, confirmations = ?,
               paid_at = ?, credited_days = ?, credited_until = ?
           WHERE id = ? AND status IN ('pending', 'expired')""",
        (
            tx_hash,
            block_number,
            confirmations,
            now,
            days,
            new_until,
            invoice_row["id"],
        ),
    )
    conn.execute(
        "UPDATE users SET paid_until = ?, updated_at = ? WHERE id = ?",
        (new_until, now, user["id"]),
    )
    audit(
        conn,
        actor,
        "invoice_paid",
        f"invoice:{invoice_row['id']}",
        f"user={user['id']} days={days} new_until={new_until} tx={tx_hash or '-'} {note}".strip(),
    )
    return {
        "invoice_id": int(invoice_row["id"]),
        "days": days,
        "paid_until": new_until,
        "tx_hash": tx_hash,
    }


def admin_confirm_invoice(invoice_id: int, tx_hash: str | None = None, note: str = "") -> dict:
    with db_tx() as conn:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if not row:
            raise LookupError("invoice_not_found")
        if row["status"] == "paid":
            raise RuntimeError("already_paid")
        if row["status"] == "cancelled":
            raise RuntimeError("cancelled")
        result = credit_invoice_row(
            conn,
            row,
            tx_hash=tx_hash or None,
            actor="admin",
            note=note or "manual confirm",
        )
        if tx_hash:
            conn.execute(
                "UPDATE transfers SET status = 'matched', invoice_id = ? "
                "WHERE lower(tx_hash) = ? AND invoice_id IS NULL",
                (invoice_id, tx_hash.lower()),
            )
        return result


def admin_grant_days(user_id: int, days: int, note: str = "") -> dict:
    if days < 1 or days > 3650:
        raise ValueError("invalid_days")
    with db_tx() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise LookupError("user_not_found")
        now = utc_now()
        new_until = compute_paid_until(user["paid_until"], days)
        conn.execute(
            "UPDATE users SET paid_until = ?, "
            "granted_days = COALESCE(granted_days, 0) + ?, updated_at = ? WHERE id = ?",
            (new_until, days, now, user_id),
        )
        audit(
            conn,
            "admin",
            "grant_days",
            f"user:{user_id}",
            f"days={days} new_until={new_until} {note}".strip(),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return serialize_user(row, conn)


def parse_gift_amount(value) -> int:
    """Подаренная сумма в USD: целое число от 0 до 3650 (0 — снять подарок)."""
    if isinstance(value, bool) or value is None:
        raise ValueError("Сумма — целое число долларов от 0 до 3650")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("Сумма — целое число долларов от 0 до 3650")
        value = int(value)
    try:
        amount = int(str(value).strip()) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        raise ValueError("Сумма — целое число долларов от 0 до 3650")
    if amount < 0 or amount > 3650:
        raise ValueError("Сумма — целое число долларов от 0 до 3650")
    return amount


def subtract_paid_days(current_iso: str | None, days: int) -> str | None:
    cur = parse_iso(current_iso)
    if not cur:
        return current_iso
    new_dt = cur - timedelta(days=max(0, int(days)))
    if new_dt <= utc_now_dt():
        return None
    return dt_to_iso(new_dt)


def admin_set_gift(user_id: int, amount_usd: int, note: str = "") -> dict:
    """Назначить пользователю подаренную оплату в USD (1 USD = 1 день).

    Сумма хранится отдельно от инвойсов и суммируется с реальными оплатами:
    влияет на paid_days_total (квота AI, лимит баннеров) и продлевает paid_until.
    Повторный вызов задаёт точную сумму (delta относительно прежней).
    """
    amount = parse_gift_amount(amount_usd)
    with db_tx() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise LookupError("user_not_found")
        old_amount = gift_amount_for_user(conn, user_id)
        delta = amount - old_amount
        now = utc_now()
        new_until = user["paid_until"]
        if delta > 0:
            new_until = compute_paid_until(new_until, delta)
        elif delta < 0:
            new_until = subtract_paid_days(new_until, -delta)
        if amount > 0:
            conn.execute(
                """INSERT INTO user_gifts(user_id, amount_usd, note, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                       amount_usd = excluded.amount_usd,
                       note = excluded.note,
                       updated_at = excluded.updated_at""",
                (user_id, amount, (note or "").strip()[:200], now),
            )
        else:
            conn.execute("DELETE FROM user_gifts WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE users SET paid_until = ?, updated_at = ? WHERE id = ?",
            (new_until, now, user_id),
        )
        audit(
            conn,
            "admin",
            "set_gift",
            f"user:{user_id}",
            f"gift_usd={amount} old_gift_usd={old_amount} new_until={new_until} {note}".strip(),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return serialize_user(row, conn)


def admin_overview() -> dict:
    with db_conn() as conn:
        now = utc_now_dt()
        users = [serialize_user(r, conn) for r in conn.execute(
            "SELECT * FROM users ORDER BY id DESC LIMIT 500"
        ).fetchall()]
        invoices = []
        for r in conn.execute(
            "SELECT * FROM invoices ORDER BY id DESC LIMIT 300"
        ).fetchall():
            item = serialize_invoice(r, now)
            item["user_id"] = int(r["user_id"])
            invoices.append(item)
        unmatched = []
        for r in conn.execute(
            "SELECT * FROM transfers WHERE status IN ('detected', 'unmatched') ORDER BY id DESC LIMIT 100"
        ).fetchall():
            unmatched.append({
                "id": int(r["id"]),
                "tx_hash": r["tx_hash"],
                "log_index": int(r["log_index"]),
                "amount_units": r["amount_units"],
                "amount_display": format_units(int(r["amount_units"])),
                "block_number": int(r["block_number"]),
                "status": r["status"],
                "created_at": r["created_at"],
            })
        installations = []
        for r in conn.execute(
            "SELECT * FROM installations ORDER BY id DESC LIMIT 500"
        ).fetchall():
            item = serialize_installation(r) or {}
            item["telegram_id"] = int(
                conn.execute("SELECT telegram_id FROM users WHERE id = ?", (r["user_id"],)).fetchone()["telegram_id"]
            ) if conn.execute("SELECT 1 FROM users WHERE id = ?", (r["user_id"],)).fetchone() else None
            installations.append(item)
        banners = admin_list_banners()
        return {
            "users": users,
            "invoices": invoices,
            "installations": installations,
            "unmatched_transfers": unmatched,
            "banners": banners,
            "pending_banners": sum(1 for b in banners if b.get("status") == "pending"),
            "wallet_configured": wallet_configured(),
            "wallet_address": WALLET_ADDRESS,
            "usdt_contract": USDT_CONTRACT,
            "chain_id": CHAIN_ID,
            "confirmations": CONFIRMATIONS,
        }


# ───────────────────────────── BSC RPC / worker ─────────────────────────────


def rpc_call(method: str, params: list, timeout: float = 12.0):
    last_err: Exception | None = None
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params,
    }).encode("utf-8")
    for url in RPC_URLS:
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "ai-chart-pro-billing/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(str(data["error"]))
            return data.get("result")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            continue
    raise RuntimeError(f"BSC RPC failed: {last_err}")


def get_block_timestamp(block_number: int) -> int | None:
    cached = _block_ts_cache.get(block_number)
    if cached is not None:
        return cached
    try:
        block = rpc_call("eth_getBlockByNumber", [hex(block_number), False], timeout=10)
        if not block or not block.get("timestamp"):
            return None
        ts = int(str(block["timestamp"]), 16)
        if len(_block_ts_cache) > 5000:
            _block_ts_cache.clear()
        _block_ts_cache[block_number] = ts
        return ts
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] block timestamp {block_number} unavailable: {exc}", flush=True)
        return None


def get_worker_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM worker_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_worker_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO worker_state(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def scan_transfers_once(latest: int | None = None) -> int:
    """Просканировать новые Transfer-логи USDT BEP20 на адрес кошелька.

    Возвращает число обработанных чанков.
    """
    if not wallet_configured():
        return 0
    if latest is None:
        latest = int(str(rpc_call("eth_blockNumber", [])), 16)
    with _head_cache_lock:
        _head_cache["block"] = latest
        _head_cache["ts"] = time.time()
    with db_tx() as conn:
        raw_last = get_worker_state(conn, "last_scanned_block")
        if raw_last is None:
            start = max(0, latest - SCAN_LOOKBACK_BLOCKS)
            set_worker_state(conn, "last_scanned_block", str(start - 1))
            last = start - 1
        else:
            last = int(raw_last)
        if last >= latest:
            return 0
        chunks = 0
        cursor = last + 1
        while cursor <= latest and chunks < SCAN_MAX_CHUNKS_PER_POLL:
            end = min(latest, cursor + SCAN_CHUNK_BLOCKS - 1)
            logs = rpc_call(
                "eth_getLogs",
                [{
                    "fromBlock": hex(cursor),
                    "toBlock": hex(end),
                    "address": USDT_CONTRACT,
                    "topics": [TRANSFER_TOPIC, None, wallet_topic()],
                }],
            )
            if logs:
                now = utc_now()
                for log in logs:
                    if not isinstance(log, dict) or log.get("removed"):
                        continue
                    try:
                        tx_hash = str(log["transactionHash"]).lower()
                        block_num = int(str(log["blockNumber"]), 16)
                        log_idx = int(str(log["logIndex"]), 16)
                        data_hex = str(log.get("data") or "0x").removeprefix("0x")
                        if not data_hex:
                            continue
                        amount_units = str(int(data_hex, 16))
                        topics = log.get("topics") or []
                        to_addr = None
                        from_addr = None
                        if len(topics) >= 3:
                            to_addr = "0x" + str(topics[2])[-40:].lower()
                            from_addr = "0x" + str(topics[1])[-40:].lower()
                        if to_addr and to_addr != WALLET_ADDRESS.lower():
                            continue
                        conn.execute(
                            """INSERT OR IGNORE INTO transfers
                               (tx_hash, log_index, from_address, to_address, amount_units,
                                block_number, status, created_at)
                               VALUES (?, ?, ?, ?, ?, ?, 'detected', ?)""",
                            (
                                tx_hash,
                                log_idx,
                                from_addr,
                                to_addr or WALLET_ADDRESS.lower(),
                                amount_units,
                                block_num,
                                now,
                            ),
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(f"[WARN] bad transfer log: {exc}", flush=True)
            chunks += 1
            cursor = end + 1
            set_worker_state(conn, "last_scanned_block", str(end))
        return chunks


def process_detected_transfers(latest: int | None = None) -> int:
    """Обработать обнаруженные переводы после набора подтверждений."""
    if latest is None:
        latest = int(str(rpc_call("eth_blockNumber", [])), 16)
    matched = 0
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM transfers WHERE status = 'detected' ORDER BY block_number ASC, id ASC"
        ).fetchall()
    for tr in rows:
        block_num = int(tr["block_number"])
        conf = latest - block_num + 1
        if conf < CONFIRMATIONS:
            continue
        block_ts = get_block_timestamp(block_num)
        block_time = (
            datetime.fromtimestamp(block_ts, tz=timezone.utc) if block_ts is not None else None
        )
        amount_units = str(tr["amount_units"])
        try:
            with db_tx() as conn:
                tr2 = conn.execute("SELECT * FROM transfers WHERE id = ?", (tr["id"],)).fetchone()
                if not tr2 or tr2["status"] != "detected":
                    continue
                candidates = conn.execute(
                    """SELECT * FROM invoices
                       WHERE status = 'pending' AND amount_units = ?
                       ORDER BY id DESC""",
                    (amount_units,),
                ).fetchall()
                chosen = None
                for inv in candidates:
                    created_block = inv["created_block"]
                    if created_block is not None and block_num < int(created_block):
                        continue
                    exp = parse_iso(inv["expires_at"])
                    # Платёж должен быть отправлен до истечения инвойса
                    # (если время блока известно). +60с допуска на расхождение часов.
                    if block_time and exp and block_time > exp + timedelta(seconds=60):
                        continue
                    if not block_time:
                        if utc_now_dt() > (exp or utc_now_dt()) + timedelta(seconds=300):
                            continue
                    chosen = inv
                    break
                if chosen:
                    existing_tx = conn.execute(
                        "SELECT id FROM invoices WHERE lower(tx_hash) = lower(?) AND id != ?",
                        (tr2["tx_hash"], chosen["id"]),
                    ).fetchone()
                    if existing_tx:
                        conn.execute(
                            "UPDATE transfers SET status = 'unmatched' WHERE id = ?",
                            (tr2["id"],),
                        )
                        continue
                    credit_invoice_row(
                        conn,
                        chosen,
                        tx_hash=tr2["tx_hash"],
                        block_number=block_num,
                        confirmations=conf,
                        actor="bsc",
                        note=f"transfer log={tr2['log_index']} amount={amount_units}",
                    )
                    conn.execute(
                        "UPDATE transfers SET status = 'matched', invoice_id = ? WHERE id = ?",
                        (chosen["id"], tr2["id"]),
                    )
                    matched += 1
                    print(
                        f"[PAID] invoice={chosen['id']} user={chosen['user_id']} "
                        f"days={chosen['days']} tx={tr2['tx_hash']} conf={conf}",
                        flush=True,
                    )
                else:
                    conn.execute(
                        "UPDATE transfers SET status = 'unmatched' WHERE id = ?",
                        (tr2["id"],),
                    )
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] process transfer {tr['tx_hash']}: {exc}", flush=True)
    return matched


def worker_tick() -> None:
    with db_conn() as conn:
        expire_stale_invoices(conn)
    if not wallet_configured():
        return
    latest = int(str(rpc_call("eth_blockNumber", [])), 16)
    with _head_cache_lock:
        _head_cache["block"] = latest
        _head_cache["ts"] = time.time()
    scan_transfers_once(latest)
    process_detected_transfers(latest)


def worker_loop() -> None:
    while not _stop_event.is_set():
        try:
            worker_tick()
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] worker: {exc}", flush=True)
        _worker_wake.wait(POLL_SEC)
        _worker_wake.clear()


# ───────────────────────────── HTTP сервер ─────────────────────────────


def latest_update_payload() -> dict:
    """Публичные метаданные последней сборки архива для локальных установок."""
    if not os.path.isfile(MANIFEST_PATH):
        raise FileNotFoundError("manifest_not_found")
    with open(MANIFEST_PATH, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    if not isinstance(manifest, dict):
        raise ValueError("manifest_invalid")
    version = str(manifest.get("version") or "").strip()
    if not version:
        raise ValueError("manifest_version_missing")
    archive = manifest.get("archive")
    if not isinstance(archive, dict):
        archive = {}
    sha256 = str(manifest.get("sha256") or archive.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("manifest_sha256_missing")
    try:
        size = int(archive.get("bytes") or manifest.get("bytes") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        raise ValueError("manifest_bytes_missing")
    try:
        files = int(archive.get("files") or manifest.get("files") or 0)
    except (TypeError, ValueError):
        files = 0
    if not os.path.isfile(ARCHIVE_PATH):
        raise FileNotFoundError("archive_not_found")
    return {
        "version": version,
        "built_at": manifest.get("built_at"),
        "license_key_id": manifest.get("license_key_id") or "",
        "sha256": sha256,
        "bytes": size,
        "files": files,
        "download_path": "/download/ai-chart-terminal.zip",
        "archive": {
            "sha256": sha256,
            "bytes": size,
            "files": files,
        },
    }


def json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "ProBilling/1.0"

    def log_message(self, fmt, *args):  # компактный лог
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}", flush=True)

    # ── helpers ──

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")

    def _json(self, code: int, obj, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json_bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in extra_headers or []:
            self.send_header(name, value)
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code: int, text: str, content_type: str, cache: str = "no-cache") -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > BANNER_JSON_MAX_BYTES:
            raise ValueError("too_large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("invalid_json")
        return data

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS:
            return False
        return True

    def _cookie_token(self, name: str = "pro_session") -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" not in part:
                continue
            k, v = part.strip().split("=", 1)
            if k == name:
                return v.strip()
        return ""

    def _client_ip(self) -> str:
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or self.client_address[0]

    def _session_cookie_header(self, token: str) -> tuple[str, str]:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        secure = proto == "https" or os.environ.get("PRO_BILLING_COOKIE_SECURE", "0") == "1"
        parts = [
            f"pro_session={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={SESSION_TTL_DAYS * 24 * 3600}",
        ]
        if secure:
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _clear_session_cookie_header(self) -> tuple[str, str]:
        return ("Set-Cookie", "pro_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")

    def _current_user(self):
        token = self._cookie_token()
        return get_session_user(token)

    def _require_user(self):
        user = self._current_user()
        if not user:
            self._json(401, {"error": "unauthorized", "message": "Нужно войти через Telegram"})
            return None
        return user

    def _require_admin(self) -> bool:
        if not ADMIN_TOKEN:
            self._json(503, {"error": "admin_disabled", "message": "Админка не настроена"})
            return False
        got = (self.headers.get("X-Admin-Token") or "").strip()
        if not got or not hmac.compare_digest(got, ADMIN_TOKEN):
            self._json(401, {"error": "admin_unauthorized", "message": "Неверный токен админа"})
            return False
        return True

    def _banner_user(self):
        """Пользователь по лицензионному токену (заголовок X-License-Token)."""
        token = self.headers.get("X-License-Token") or ""
        if not token:
            self._json(401, {"error": "license_required", "message": "Требуется токен лицензии."})
            return None
        try:
            payload = verify_license_token(token)
        except LicenseError as exc:
            self._json(exc.status, {"error": exc.code, "message": exc.message})
            return None
        try:
            sub = int(payload.get("sub") or 0)
        except (TypeError, ValueError):
            self._json(401, {"error": "invalid_token", "message": "Некорректный payload лицензии"})
            return None
        with db_conn() as conn:
            user = conn.execute("SELECT * FROM users WHERE telegram_id=?", (sub,)).fetchone()
        if not user:
            self._json(404, {"error": "user_not_found", "message": "Пользователь не найден"})
            return None
        if not is_paid_active(user["paid_until"]):
            self._json(403, {"error": "payment_required", "message": "Оплата доступа истекла."})
            return None
        return user

    def _send_banner_file(
        self,
        banner: sqlite3.Row | None,
        filename: str,
        *,
        public_only: bool = False,
    ) -> None:
        if banner is None or not filename or os.path.basename(filename) != filename:
            return self._json(404, {"error": "not_found"})
        if not re.match(r"^banner_\d+(?:_v\d+)?_(?:pc|mobile)\.(png|jpg|webp)$", filename):
            return self._json(404, {"error": "not_found"})
        if filename not in _banner_allowed_files(banner, public_only=public_only):
            return self._json(404, {"error": "not_found"})
        full = os.path.join(BANNERS_DIR, filename)
        if not os.path.isfile(full):
            return self._json(404, {"error": "not_found"})
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            return self._json(500, {"error": "internal_error", "message": "Не удалось прочитать файл"})
        self.send_response(200)
        self.send_header("Content-Type", BANNER_EXT_MIME[os.path.splitext(filename)[1]])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _serve_banner_file(self, banner_id: int, filename: str) -> None:
        user = self._banner_user()
        if not user:
            return
        banner = get_banner_for_user(int(user["id"]), banner_id)
        self._send_banner_file(banner, filename, public_only=False)

    def _serve_public_banner_file(self, banner_id: int, filename: str) -> None:
        self._send_banner_file(
            get_active_paid_banner(banner_id), filename, public_only=True
        )

    def _serve_admin_banner_file(self, banner_id: int, filename: str) -> None:
        with db_conn() as conn:
            banner = conn.execute(
                "SELECT * FROM banners WHERE id=?", (int(banner_id),)
            ).fetchone()
        self._send_banner_file(banner, filename, public_only=False)

    def _redirect_to_banner(self, banner: sqlite3.Row) -> None:
        link = str(banner["link_url"] or "")
        if not link:
            link = str(_banner_fields(banner).get("link_url") or "/")
        self.send_response(302)
        self.send_header("Location", link)
        self.send_header("Content-Length", "0")
        self._security_headers()
        self.end_headers()

    def _serve_static_file(self, rel_path: str) -> None:
        safe = os.path.basename(rel_path)
        if safe != rel_path or not safe or safe.startswith("."):
            return self._json(404, {"error": "not_found"})
        full = os.path.realpath(os.path.join(STATIC_DIR, safe))
        if not full.startswith(os.path.realpath(STATIC_DIR) + os.sep) or not os.path.isfile(full):
            return self._json(404, {"error": "not_found"})
        ctype = {
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(safe)[1], "application/octet-stream")
        with open(full, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _serve_page(self, filename: str) -> None:
        path = os.path.join(BASE_DIR, filename)
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except FileNotFoundError:
            return self._json(500, {"error": "page_missing"})
        self._html(200, body)

    def _config_payload(self) -> dict:
        bot = load_telegram_config()
        return {
            "bot_username": bot["bot_username"],
            "bot_configured": bool(bot["bot_token"] and bot["bot_username"]),
            "wallet_address": WALLET_ADDRESS,
            "wallet_configured": wallet_configured(),
            "usdt_contract": USDT_CONTRACT,
            "chain_id": CHAIN_ID,
            "network": "BEP20 (BNB Smart Chain)",
            "invoice_ttl_sec": INVOICE_TTL_SEC,
            "min_days": 1,
            "max_days": MAX_DAYS,
            "rate_usdt_per_day": 1,
            "confirmations": CONFIRMATIONS,
            "dev_mode": DEV_MODE,
            "test_mode": TEST_MODE,
            "activation_code_ttl_sec": ACTIVATION_CODE_TTL_SEC,
            "license_max_active_pairs": LICENSE_MAX_ACTIVE_PAIRS,
            "license_key_id": license_key_id() if Ed25519PrivateKey is not None else "",
            "downloads": {
                "archive": "/download/ai-chart-terminal.zip",
                "free": "/download/ai-chart-terminal.zip",
                "paid": "/download/ai-chart-terminal.zip",
            },
        }

    def _me_payload(self, user_row: sqlite3.Row) -> dict:
        user = serialize_user(user_row)
        invoices = list_invoices_for_user(int(user_row["id"]), limit=50)
        return {
            "user": user,
            "invoices": invoices,
            "license": license_payload_for_user(int(user_row["id"])),
            "downloads": {
                "archive": "/download/ai-chart-terminal.zip",
                "free": "/download/ai-chart-terminal.zip",
                "paid": "/download/ai-chart-terminal.zip",
            },
        }

    def _serve_archive(self, file_path: str, download_name: str, *, public_cache: bool = False) -> None:
        if not os.path.isfile(file_path):
            return self._json(404, {
                "error": "archive_not_available",
                "message": "Архив ещё не опубликован",
            })
        size = os.path.getsize(file_path)
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "public, max-age=300" if public_cache else "no-store")
        self._security_headers()
        self.end_headers()
        with open(file_path, "rb") as fh:
            while True:
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    # ── OPTIONS / GET ──

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._security_headers()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            # страницы
            if path in ("/", "/index.html"):
                return self._serve_page("page-pro.html")
            if path in ("/admin", "/admin/index.html"):
                return self._serve_page("page-admin.html")
            if path.startswith("/static/"):
                return self._serve_static_file(path[len("/static/"):])

            # API
            if path == "/healthz":
                return self._json(200, {
                    "status": "ok",
                    "service": "pro-billing",
                    "wallet_configured": wallet_configured(),
                    "bot_configured": bool(load_telegram_config()["bot_username"]),
                    "dev_mode": DEV_MODE,
                    "test_mode": TEST_MODE,
                    "worker_enabled": not DISABLE_WORKER,
                })
            if path == "/config":
                return self._json(200, self._config_payload())

            if path == "/license/public-key":
                return self._json(200, {
                    "algorithm": "Ed25519",
                    "key_id": license_key_id(),
                    "public_key_pem": license_public_key_pem(),
                })

            if path == "/updates/latest":
                try:
                    payload = latest_update_payload()
                except FileNotFoundError:
                    return self._json(404, {
                        "error": "update_not_available",
                        "message": "Обновление ещё не опубликовано",
                    })
                except (ValueError, json.JSONDecodeError) as exc:
                    return self._json(503, {
                        "error": "update_manifest_invalid",
                        "message": str(exc),
                    })
                return self._json(200, payload)

            if path in (
                "/free", "/free.zip", "/download/free.zip",
                "/archive", "/archive.zip", "/download/archive", "/download/archive.zip",
                "/ai-chart-terminal.zip", "/download/ai-chart-terminal.zip",
            ):
                return self._serve_archive(
                    ARCHIVE_PATH, "ai-chart-terminal.zip", public_cache=True
                )
            # Старые ссылки на «оплаченный» архив: отдаём тот же единый архив,
            # сохраняя проверку активной оплаты для обратной совместимости.
            if path in ("/paid", "/paid.zip", "/download/paid", "/download/paid.zip"):
                user = self._require_user()
                if not user:
                    return
                if not is_paid_active(user["paid_until"]):
                    return self._json(403, {
                        "error": "payment_required",
                        "message": "Скачивание архива по старой ссылке доступно при активной оплате.",
                    })
                return self._serve_archive(
                    ARCHIVE_PATH, "ai-chart-terminal.zip", public_cache=False
                )

            if path == "/me":
                user = self._require_user()
                if not user:
                    return
                return self._json(200, self._me_payload(user))

            if path == "/invoices":
                user = self._require_user()
                if not user:
                    return
                return self._json(200, {"invoices": list_invoices_for_user(int(user["id"]))})

            m = re.fullmatch(r"/invoices/(\d+)", path)
            if m:
                user = self._require_user()
                if not user:
                    return
                inv = get_invoice_for_user(int(m.group(1)), int(user["id"]))
                if not inv:
                    return self._json(404, {"error": "not_found"})
                return self._json(200, {"invoice": inv})

            # админка
            if path == "/admin/overview":
                if not self._require_admin():
                    return
                return self._json(200, admin_overview())

            if path == "/admin/users":
                if not self._require_admin():
                    return
                return self._json(200, {"users": admin_overview()["users"]})

            if path == "/admin/invoices":
                if not self._require_admin():
                    return
                return self._json(200, {"invoices": admin_overview()["invoices"]})

            if path == "/admin/banners":
                if not self._require_admin():
                    return
                banners = admin_list_banners()
                return self._json(200, {
                    "banners": banners,
                    "pending": sum(1 for b in banners if b.get("status") == "pending"),
                })

            m = re.fullmatch(r"/admin/banners/(\d+)/file/([A-Za-z0-9._-]+)", path)
            if m:
                if not self._require_admin():
                    return
                return self._serve_admin_banner_file(int(m.group(1)), m.group(2))

            # рекламные баннеры (токен лицензии в заголовке X-License-Token)
            if path == "/banners":
                user = self._banner_user()
                if not user:
                    return
                banners = list_banners_for_user(int(user["id"]))
                with db_conn() as conn:
                    limit = banner_limit_for_user(conn, int(user["id"]))
                    history_days = banner_history_days_for_user(conn, int(user["id"]))
                return self._json(200, {
                    "banners": [serialize_banner(r) for r in banners],
                    "limit": int(limit),
                    "paid_days_history": int(history_days),
                    "cooldown_hours": 24,
                })

            if path == "/banners/active":
                user = self._banner_user()
                if not user:
                    return
                banners = list_banners_for_user(int(user["id"]))
                return self._json(200, {
                    "banners": [serialize_banner(r, with_stats=False) for r in banners]
                })

            # публичный показ: только одобренные, при активной Pro, в пределах лимита
            if path == "/banners/public":
                banners = list_public_banners()
                return self._json(200, {
                    "banners": [serialize_public_banner(r) for r in banners]
                })

            m = re.fullmatch(r"/banners/public/file/(\d+)/([A-Za-z0-9._-]+)", path)
            if m:
                return self._serve_public_banner_file(int(m.group(1)), m.group(2))

            m = re.fullmatch(r"/banners/public/click/(\d+)", path)
            if m:
                bid = int(m.group(1))
                banner = get_active_paid_banner(bid)
                if not banner:
                    return self._json(404, {"error": "not_found"})
                try:
                    record_banner_click(bid, int(banner["user_id"]))
                except LookupError:
                    return self._json(404, {"error": "not_found"})
                return self._redirect_to_banner(banner)

            m = re.fullmatch(r"/banners/click/(\d+)", path)
            if m:
                user = self._banner_user()
                if not user:
                    return
                bid = int(m.group(1))
                banner = get_banner_for_user(int(user["id"]), bid)
                if not banner:
                    return self._json(404, {"error": "not_found"})
                try:
                    record_banner_click(bid, int(user["id"]))
                except LookupError:
                    return self._json(404, {"error": "not_found"})
                return self._redirect_to_banner(banner)

            m = re.fullmatch(r"/banners/file/(\d+)/([A-Za-z0-9._-]+)", path)
            if m:
                return self._serve_banner_file(int(m.group(1)), m.group(2))

            return self._json(404, {"error": "not_found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": "internal_error", "message": str(exc)})

    # ── POST ──

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if not self._check_origin():
                return self._json(403, {"error": "bad_origin"})
            try:
                body = self._read_json()
            except Exception:
                return self._json(400, {"error": "invalid_json"})

            if path == "/license/activate":
                try:
                    res = activate_installation(
                        str(body.get("code") or ""),
                        str(body.get("installation_id") or ""),
                        str(body.get("device_name") or ""),
                        str(body.get("app_version") or ""),
                        self._client_ip(),
                    )
                except LicenseError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                return self._json(200, res)

            if path == "/license/check":
                try:
                    res = check_installation(
                        str(body.get("installation_id") or ""),
                        str(body.get("token") or ""),
                        self._client_ip(),
                        str(body.get("app_version") or ""),
                    )
                except LicenseError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                return self._json(200, res)

            if path == "/license/code":
                user = self._require_user()
                if not user:
                    return
                try:
                    res = create_activation_code(int(user["id"]))
                except LicenseError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                return self._json(201, {"ok": True, **res})

            if path == "/license/unbind":
                user = self._require_user()
                if not user:
                    return
                ok = unbind_installation(int(user["id"]))
                if not ok:
                    return self._json(404, {"error": "no_active_installation",
                                            "message": "Активной установки нет"})
                return self._json(200, {"ok": True})

            if path == "/auth/telegram":
                payload = {k: v for k, v in body.items() if k != "hash"}
                payload["hash"] = body.get("hash")
                payload = {k: v for k, v in payload.items() if v is not None}
                cfg = load_telegram_config()
                ok, err = verify_telegram_payload(payload, cfg["bot_token"])
                if not ok:
                    return self._json(400, {"error": "telegram_auth_failed", "message": err})
                user = upsert_telegram_user(payload)
                token = create_session(
                    user["id"],
                    user_agent=self.headers.get("User-Agent") or "",
                    ip=self._client_ip(),
                )
                with db_conn() as conn:
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
                return self._json(
                    200,
                    {"ok": True, **self._me_payload(row)},
                    extra_headers=[self._session_cookie_header(token)],
                )

            if path == "/auth/dev" and DEV_MODE:
                try:
                    tg_id = int(body.get("telegram_id") or 1)
                except (TypeError, ValueError):
                    return self._json(400, {"error": "invalid_telegram_id"})
                if tg_id <= 0:
                    return self._json(400, {"error": "invalid_telegram_id"})
                user = upsert_telegram_user({
                    "id": tg_id,
                    "username": str(body.get("username") or f"dev_{tg_id}"),
                    "first_name": str(body.get("first_name") or "Dev"),
                })
                token = create_session(
                    user["id"],
                    user_agent=self.headers.get("User-Agent") or "",
                    ip=self._client_ip(),
                )
                with db_conn() as conn:
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
                return self._json(
                    200,
                    {"ok": True, **self._me_payload(row)},
                    extra_headers=[self._session_cookie_header(token)],
                )

            if path == "/auth/logout":
                token = self._cookie_token()
                delete_session(token)
                return self._json(
                    200,
                    {"ok": True},
                    extra_headers=[self._clear_session_cookie_header()],
                )

            if path == "/invoices":
                user = self._require_user()
                if not user:
                    return
                try:
                    days = parse_days(body.get("days"))
                except ValueError:
                    return self._json(400, {
                        "error": "invalid_days",
                        "message": f"Количество суток — целое число от 1 до {MAX_DAYS}",
                    })
                if not wallet_configured():
                    return self._json(503, {
                        "error": "wallet_not_configured",
                        "message": "Приём USDT ещё не настроен: не указан BEP20-кошелёк",
                    })
                try:
                    inv = create_invoice(int(user["id"]), days)
                except RuntimeError as exc:
                    if str(exc) == "no_unique_amount":
                        return self._json(503, {
                            "error": "no_unique_amount",
                            "message": "Слишком много активных инвойсов, попробуйте позже",
                        })
                    raise
                return self._json(201, {"invoice": inv})

            m = re.fullmatch(r"/invoices/(\d+)/cancel", path)
            if m:
                user = self._require_user()
                if not user:
                    return
                ok = cancel_invoice(int(m.group(1)), int(user["id"]))
                if not ok:
                    return self._json(404, {"error": "not_cancellable"})
                return self._json(200, {"ok": True})

            # админские действия
            m = re.fullmatch(r"/admin/users/(\d+)/grant", path)
            if m:
                if not self._require_admin():
                    return
                try:
                    days = int(body.get("days"))
                except (TypeError, ValueError):
                    return self._json(400, {"error": "invalid_days"})
                try:
                    user_obj = admin_grant_days(
                        int(m.group(1)), days, str(body.get("note") or "")
                    )
                except ValueError:
                    return self._json(400, {"error": "invalid_days", "message": "Дней от 1 до 3650"})
                except LookupError:
                    return self._json(404, {"error": "user_not_found"})
                return self._json(200, {"ok": True, "user": user_obj})

            m = re.fullmatch(r"/admin/users/(\d+)/gift", path)
            if m:
                if not self._require_admin():
                    return
                try:
                    amount = parse_gift_amount(body.get("amount_usd"))
                except ValueError as exc:
                    return self._json(400, {"error": "invalid_amount", "message": str(exc)})
                try:
                    user_obj = admin_set_gift(
                        int(m.group(1)), amount, str(body.get("note") or "")
                    )
                except LookupError:
                    return self._json(404, {"error": "user_not_found"})
                return self._json(200, {"ok": True, "user": user_obj})

            m = re.fullmatch(r"/admin/invoices/(\d+)/confirm", path)
            if m:
                if not self._require_admin():
                    return
                try:
                    res = admin_confirm_invoice(
                        int(m.group(1)),
                        str(body.get("tx_hash") or "").strip() or None,
                        str(body.get("note") or ""),
                    )
                except LookupError:
                    return self._json(404, {"error": "invoice_not_found"})
                except RuntimeError as exc:
                    code = 409 if str(exc) in ("already_paid", "duplicate_tx", "cancelled") else 400
                    return self._json(code, {"error": str(exc)})
                return self._json(200, {"ok": True, **res})

            m = re.fullmatch(r"/admin/users/(\d+)/unbind-license", path)
            if m:
                if not self._require_admin():
                    return
                ok = unbind_installation(int(m.group(1)), actor="admin")
                if not ok:
                    return self._json(404, {"error": "no_active_installation"})
                return self._json(200, {"ok": True})

            # админская модерация баннеров
            m = re.fullmatch(r"/admin/banners/(\d+)/(approve|reject|delete)", path)
            if m:
                if not self._require_admin():
                    return
                bid = int(m.group(1))
                action = m.group(2)
                try:
                    if action == "approve":
                        row = admin_approve_banner(bid)
                        return self._json(200, {
                            "ok": True,
                            "banner": serialize_admin_banner(row),
                        })
                    if action == "reject":
                        row = admin_reject_banner(bid, str(body.get("reason") or ""))
                        return self._json(200, {
                            "ok": True,
                            "banner": serialize_admin_banner(row),
                        })
                    res = admin_delete_banner(
                        bid,
                        reason=str(body.get("reason") or ""),
                        compensate_days=body.get("compensate_days") or 0,
                    )
                    return self._json(200, {"ok": True, **res})
                except BannerError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                except LookupError:
                    return self._json(404, {"error": "banner_not_found", "message": "Баннер не найден"})

            # рекламные баннеры (управление; токен лицензии в заголовке X-License-Token)
            if path == "/banners":
                user = self._banner_user()
                if not user:
                    return
                try:
                    res = create_banner(
                        int(user["id"]),
                        str(body.get("link") or ""),
                        body.get("pc") if body.get("pc") is not None else {},
                        body.get("mobile") if body.get("mobile") is not None else {},
                        rules_accepted=body.get("rules_accepted"),
                    )
                except BannerError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                except LookupError:
                    return self._json(404, {"error": "not_found"})
                notify_admin_banner_submitted(res, user, event="new")
                return self._json(200, {"banner": serialize_banner(res)})

            m = re.fullmatch(r"/banners/(\d+)", path)
            if m:
                user = self._banner_user()
                if not user:
                    return
                try:
                    res = update_banner(
                        int(user["id"]),
                        int(m.group(1)),
                        None if body.get("link") is None else str(body.get("link") or ""),
                        body.get("pc") if body.get("pc") is not None else None,
                        body.get("mobile") if body.get("mobile") is not None else None,
                        rules_accepted=body.get("rules_accepted"),
                    )
                except BannerError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                except LookupError:
                    return self._json(404, {"error": "not_found"})
                notify_admin_banner_submitted(res, user, event="update")
                return self._json(200, {"banner": serialize_banner(res)})

            if path == "/banners/impression":
                user = self._banner_user()
                if not user:
                    return
                try:
                    banner_id = int(body.get("banner_id") or 0)
                    if banner_id <= 0:
                        raise ValueError("invalid_banner_id")
                    record_banner_impression(banner_id, int(user["id"]))
                except (ValueError, TypeError):
                    return self._json(400, {"error": "invalid_banner_id"})
                except LookupError:
                    return self._json(404, {"error": "not_found"})
                return self._json(200, {"ok": True})

            if path == "/banners/public/impression":
                try:
                    banner_id = int(body.get("banner_id") or 0)
                    if banner_id <= 0:
                        raise ValueError("invalid_banner_id")
                except (ValueError, TypeError):
                    return self._json(400, {"error": "invalid_banner_id"})
                banner = get_active_paid_banner(banner_id)
                if not banner:
                    return self._json(404, {"error": "not_found"})
                record_banner_impression(banner_id, int(banner["user_id"]))
                return self._json(200, {"ok": True})

            return self._json(404, {"error": "not_found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": "internal_error", "message": str(exc)})


    def do_PUT(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if not self._check_origin():
                return self._json(403, {"error": "bad_origin"})
            try:
                body = self._read_json()
            except Exception:
                return self._json(400, {"error": "invalid_json"})
            m = re.fullmatch(r"/banners/(\d+)", path)
            if m:
                user = self._banner_user()
                if not user:
                    return
                try:
                    res = update_banner(
                        int(user["id"]),
                        int(m.group(1)),
                        None if body.get("link") is None else str(body.get("link") or ""),
                        body.get("pc") if body.get("pc") is not None else None,
                        body.get("mobile") if body.get("mobile") is not None else None,
                        rules_accepted=body.get("rules_accepted"),
                    )
                except BannerError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                except LookupError:
                    return self._json(404, {"error": "not_found"})
                notify_admin_banner_submitted(res, user, event="update")
                return self._json(200, {"banner": serialize_banner(res)})
            return self._json(404, {"error": "not_found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": "internal_error", "message": str(exc)})

    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            m = re.fullmatch(r"/banners/(\d+)", path)
            if m:
                user = self._banner_user()
                if not user:
                    return
                if not delete_banner(int(user["id"]), int(m.group(1))):
                    return self._json(404, {"error": "not_found"})
                return self._json(200, {"ok": True, "deleted": int(m.group(1))})
            m = re.fullmatch(r"/admin/banners/(\d+)", path)
            if m:
                if not self._require_admin():
                    return
                try:
                    res = admin_delete_banner(int(m.group(1)))
                except BannerError as exc:
                    return self._json(exc.status, {"error": exc.code, "message": exc.message})
                except LookupError:
                    return self._json(404, {"error": "banner_not_found", "message": "Баннер не найден"})
                return self._json(200, {"ok": True, **res})
            return self._json(404, {"error": "not_found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": "internal_error", "message": str(exc)})


def main() -> None:
    ensure_schema()
    try:
        pem = license_public_key_pem()
        print(
            f"[INFO] license key loaded: path={LICENSE_PRIVATE_KEY_PATH} "
            f"key_id={license_key_id()} public-key-bytes={len(pem)}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] license key unavailable: {exc}", flush=True)
    cfg = load_telegram_config()
    if WALLET_ADDRESS and not valid_address(WALLET_ADDRESS):
        print(f"[WARN] invalid PRO_BILLING_WALLET_ADDRESS={WALLET_ADDRESS!r}", flush=True)
    if not DISABLE_WORKER:
        t = threading.Thread(target=worker_loop, name="bsc-worker", daemon=True)
        t.start()
    print(
        f"pro-billing on http://{HOST}:{PORT} | db={DB_PATH} | "
        f"bot={'@' + cfg['bot_username'] if cfg['bot_username'] else 'NOT SET'} | "
        f"wallet={'SET' if wallet_configured() else 'NOT SET'} | "
        f"dev={DEV_MODE} test={TEST_MODE} worker={'OFF' if DISABLE_WORKER else 'ON'}",
        flush=True,
    )
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _stop_event.set()
        _worker_wake.set()
        srv.server_close()


if __name__ == "__main__":
    main()
