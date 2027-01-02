#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сервис регистрации пользователей бота через Telegram.

Особенности:
  * Только стандартная библиотека Python — не требует зависимостей и пересборки контейнеров.
  * Живёт на 127.0.0.1:5100, наружу отдаётся Caddy:
      - https://osdal.duckdns.org/bot-api/registration/{config,telegram}  (публичные)
      - https://scalper-bot.duckdns.org/bot-api/registration/*           (админка, за Basic auth)
  * Пишет в ту же БД, что и торговый API: /opt/trading-bot/data/bot_live.db
  * Конфиг (токен бота) читается на каждый запрос — перезапуск не нужен.
"""

import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import sqlite3
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

try:
    from profile import get_profile, render_profile_html, get_positions
except Exception:  # noqa: BLE001
    import sys as _sys, os as _os
    _sys.path.insert(0, _os.path.dirname(os.path.abspath(__file__)))
    from profile import get_profile, render_profile_html, get_positions

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_PATH = os.environ.get("REGISTRATION_DB", os.path.join(BASE_DIR, "data", "bot_live.db"))
CONFIG_PATH = os.environ.get(
    "REGISTRATION_CONFIG", os.path.join(BASE_DIR, "data", "registration_config.json")
)
HOST = os.environ.get("REGISTRATION_HOST", "127.0.0.1")
PORT = int(os.environ.get("REGISTRATION_PORT", "5100"))
PRO_BILLING_DB = os.environ.get(
    "PRO_BILLING_DB", os.path.join(BASE_DIR, "pro-billing", "data", "billing.db")
)
PRO_BILLING_ENV = os.environ.get(
    "PRO_BILLING_ENV", os.path.join(BASE_DIR, "pro-billing", ".env")
)
PRO_BILLING_URL = os.environ.get("PRO_BILLING_URL", "http://127.0.0.1:5110").rstrip("/")
SUPPORT_CONFIG_PATH = os.environ.get(
    "SUPPORT_CONFIG", os.path.join(BASE_DIR, "data", "support_config.json")
)
INSTALLATION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SUPPORT_MAX_LEN = 2000
SUPPORT_RATE_LIMIT = 10
SUPPORT_RATE_WINDOW_SEC = 600

# Свежесть подписи Telegram (секунды). 1 сутки — с запасом на смену часового пояса.
MAX_AUTH_AGE_SEC = 24 * 60 * 60

ALLOWED_ORIGINS = {
    "https://osdal.duckdns.org",
    "https://ai-chart.duckdns.org",
    "https://scalper-bot.duckdns.org",
    "https://92-5-180-72.sslip.io",
    "http://localhost:5176",
    "http://127.0.0.1:5176",
}

STATUSES = {"active", "pending", "blocked"}


# ───────────────────────────── утилиты ──────────────────────────────

def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def table_columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def ensure_schema() -> None:
    """Добавляет недостающие колонки в users (идемпотентно)."""
    additions = {
        "telegram_id": "INTEGER",
        "telegram_username": "TEXT",
        "first_name": "TEXT",
        "last_name": "TEXT",
        "photo_url": "TEXT",
        "phone": "TEXT",
        "notes": "TEXT",
        "status": "TEXT NOT NULL DEFAULT 'active'",
        "source": "TEXT NOT NULL DEFAULT 'telegram'",
        "last_login_at": "TEXT",
        "registered_via": "TEXT",
        "consent_messages": "INTEGER NOT NULL DEFAULT 0",
        "consent_at": "TEXT",
        "installation_id": "TEXT",
    }
    with connect() as conn:
        cols = table_columns(conn, "users")
        if not cols:
            raise RuntimeError(f"таблица users не найдена в {DB_PATH}")
        for name, ddl in additions.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_telegram_id "
            "ON users(telegram_id) WHERE telegram_id IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_installation_id "
            "ON users(installation_id) WHERE installation_id IS NOT NULL"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                installation_id TEXT,
                telegram_id INTEGER,
                direction TEXT NOT NULL,
                message TEXT NOT NULL,
                telegram_delivered INTEGER NOT NULL DEFAULT 0,
                telegram_error TEXT,
                admin_read_at TEXT,
                client_read_at TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_messages_user "
            "ON support_messages(user_id, id)"
        )
        conn.commit()


def load_config() -> dict:
    """Токен/username бота: env имеет приоритет, иначе data/registration_config.json."""
    cfg = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh) or {}
    except FileNotFoundError:
        cfg = {}
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] не удалось прочитать {CONFIG_PATH}: {exc}", flush=True)
        cfg = {}

    token = os.environ.get("TELEGRAM_REG_BOT_TOKEN") or cfg.get("bot_token") or ""
    username = os.environ.get("TELEGRAM_REG_BOT_USERNAME") or cfg.get("bot_username") or ""
    name = cfg.get("bot_name") or ""
    return {
        "bot_token": token.strip(),
        "bot_username": username.strip().lstrip("@"),
        "bot_name": name.strip(),
    }


# ── Проверка ключей Binance через подписанный запрос ─────────────────────────

def verify_binance_keys(api_key: str, api_secret: str) -> tuple[bool, str]:
    """Проверяет ключ подписанным GET /fapi/v2/account.

    Возвращает (ok, человекочитаемый результат).lized Это же подтверждает,
    что IP сервера в whitelist ключа и что права Futures включены.
    """
    try:
        ts = int(time.time() * 1000)
        query = f"recvWindow=5000&timestamp={ts}"
        sig = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            f"https://fapi.binance.com/fapi/v2/account?{query}&signature={sig}",
            headers={"X-MBX-APIKEY": api_key},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        can_trade = bool(data.get("canTrade"))
        can_withdraw = bool(data.get("canWithdraw"))
        balance = data.get("totalWalletBalance")
        parts = ["✅ Ключи Binance рабочие: подключение и подпись подтверждены."]
        parts.append("Торговля фьючерсами: " + ("разрешена" if can_trade else "НЕ разрешена"))
        if can_withdraw:
            parts.append("⚠️ Внимание: у ключа включён вывод средств — лучше отключить его.")
        if balance is not None:
            parts.append(f"Баланс фьючерсов: {balance} USDT")
        return True, "\n".join(parts)
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        code = body.get("code")
        msg = str(body.get("msg") or exc)
        if code in (-2015, -2014, -1022):
            detail = " ключ неверный, закрыт, истёк или у него нет прав Futures. Проверьте ключ в Binance."
        elif code == -1003:
            detail = " запрос с IP нашего сервера заблокирован Binance — добавьте IP сервера в whitelist ключа."
        elif code == -1002:
            detail = " запрос отклонён (неверный timestamp) — проверьте время на сервере."
        else:
            detail = f" ответ Binance: {msg}"
        return False, "❌ Ключи Binance НЕ работают." + detail
    except Exception as exc:  # noqa: BLE001
        return False, "❌ Не удалось проверить ключи Binance: " + str(exc)


# ── Ключи Binance клиента (шифрование совместимо с api-server/lib/keystore.ts) ──

def _master_key() -> bytes | None:
    """Мастер-ключ из .env.live (base64, 32 байта). Читаем лениво."""
    for env_file in (os.path.join(BASE_DIR, ".env.live"), os.path.join(BASE_DIR, ".env")):
        try:
            with open(env_file, "r", encoding="utf-8") as fh:
                for line in fh:
                    m = re.match(r"^(PLATFORM_MASTER_KEY|SUPPORT_BOT_MASTER_KEY)\s*=\s*(.*)$", line.strip())
                    if m:
                        raw = m.group(2).strip().strip('"').strip("'")
                        if not raw:
                            continue
                        try:
                            key = base64.b64decode(raw)
                            if len(key) == 32:
                                return key
                        except Exception:
                            pass
        except FileNotFoundError:
            continue
    token = os.environ.get("PLATFORM_MASTER_KEY") or os.environ.get("SUPPORT_BOT_MASTER_KEY") or ""
    if token:
        try:
            key = base64.b64decode(token)
            if len(key) == 32:
                return key
        except Exception:
            pass
    return None


def _encrypt_secret(plain: str) -> tuple[str, str]:
    """AES-256-GCM: возвращает (ciphertext||tag в base64, iv в base64)."""
    key = _master_key()
    if key is None:
        raise RuntimeError("PLATFORM_MASTER_KEY не настроен")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise RuntimeError("cryptography не установлен — нельзя зашифровать ключ")
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, plain.encode("utf-8"), None)
    return base64.b64encode(ct).decode(), base64.b64encode(iv).decode()


def _decrypt_secret(ciphertext_b64: str, iv_b64: str) -> str:
    key = _master_key()
    if key is None:
        raise RuntimeError("PLATFORM_MASTER_KEY не настроен")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise RuntimeError("cryptography не установлен — нельзя расшифровать ключ")
    ct = base64.b64decode(ciphertext_b64)
    iv = base64.b64decode(iv_b64)
    return AESGCM(key).decrypt(iv, ct, None).decode("utf-8")


def _mask_key(value: str) -> str:
    s = str(value or "")
    if len(s) <= 8:
        return "*" * len(s)
    return "*" * (len(s) - 4) + s[-4:]


def get_client_key(client_id: int, reveal: bool = False) -> dict | None:
    """Ключи клиента. По умолчанию только маска; reveal=True — расшифровать."""
    with connect() as conn:
        row = conn.execute(
            """SELECT id, api_key_mask, api_key_enc, api_secret_enc, iv, label,
                      ip_whitelisted, status, updated_at
               FROM client_api_keys WHERE client_id = ? ORDER BY id DESC LIMIT 1""",
            (client_id,),
        ).fetchone()
    if row is None:
        return None
    result = {
        "id": row["id"],
        "mask": row["api_key_mask"],
        "label": row["label"],
        "ipWhitelisted": bool(row["ip_whitelisted"]) if row["ip_whitelisted"] is not None else None,
        "status": row["status"],
        "updatedAt": row["updated_at"],
        "masterKeyReady": _master_key() is not None,
    }
    if reveal:
        try:
            result["apiKey"] = _decrypt_secret(row["api_key_enc"], row["iv"])
            result["apiSecret"] = _decrypt_secret(row["api_secret_enc"], row["iv"])
        except Exception as exc:
            result["error"] = str(exc)
    return result


def save_client_key(client_id: int, api_key: str, api_secret: str, label: str = "",
                    ip_whitelisted: bool = True) -> dict:
    """Создать/заменить ключ клиента (шифруется AES-256-GCM)."""
    api_key = (api_key or "").strip()
    api_secret = (api_secret or "").strip()
    if not api_key or not api_secret:
        raise ValueError("Введите API key и API secret")
    key_enc, iv = _encrypt_secret(api_key)
    secret_enc, _ = _encrypt_secret(api_secret)
    mask = _mask_key(api_key)
    now = utc_now()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id FROM client_api_keys WHERE client_id = ? ORDER BY id DESC LIMIT 1",
            (client_id,),
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE client_api_keys SET api_key_mask=?, api_key_enc=?, api_secret_enc=?,
                       iv=?, label=?, ip_whitelisted=?, status='active', last_error=NULL, updated_at=?
                   WHERE id=?""",
                (mask, key_enc, secret_enc, iv, label or None,
                 1 if ip_whitelisted else 0, now, existing["id"]),
            )
            key_id = int(existing["id"])
        else:
            cur = conn.execute(
                """INSERT INTO client_api_keys
                       (client_id, exchange, label, api_key_mask, api_key_enc,
                        api_secret_enc, iv, key_version, ip_whitelisted, status,
                        created_at, updated_at)
                   VALUES (?, 'binance', ?, ?, ?, ?, ?, 1, ?, 'active', ?, ?)""",
                (client_id, label or None, mask, key_enc, secret_enc, iv,
                 1 if ip_whitelisted else 0, now, now),
            )
            key_id = int(cur.lastrowid)
        conn.commit()
    return {"id": key_id, "mask": mask, "label": label or None, "updatedAt": now}


def delete_client_key(client_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM client_api_keys WHERE client_id = ?", (client_id,))
        conn.commit()


def get_default_gift() -> float:
    """Стартовый подарок новым клиентам (USD). Хранится в registration_config.json."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh) or {}
        value = float(cfg.get("default_gift_usd") or 0)
        return round(max(0.0, min(value, 100_000.0)), 4)
    except Exception:  # noqa: BLE001
        return 0.0


def set_default_gift(value: float) -> float:
    """Задаёт стартовый подарок новым клиентам (только админский эндпоинт)."""
    amount = round(float(value), 4)
    if amount < 0 or amount > 100_000:
        raise ValueError("Подарок должен быть от 0 до 100000 USD")
    cfg = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh) or {}
    except FileNotFoundError:
        pass
    cfg["default_gift_usd"] = amount
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    return amount


# ───────────────────────── Telegram login widget ─────────────────────────

def verify_telegram_payload(payload: dict, bot_token: str) -> tuple[bool, str]:
    """Проверка подписи Telegram Login Widget."""
    if not bot_token:
        return False, "Бот ещё не настроен: нет токена"
    check_hash = str(payload.get("hash") or "")
    if not check_hash:
        return False, "Отсутствует hash"

    # Telegram добавил в колбэк поле `consent` (подтверждение request_access=write),
    # но НЕ включает его в подпись. Исключаем и его, и служебный hash.
    # Значения приводим к строке: JSON-булевы (_fields consent) и числа должны
    # давать тот же вид, что в query-строке виджета.
    ignored = {"hash", "consent", "installation_id"}
    data_check_string = "\n".join(
        f"{key}={payload[key]}"
        for key in sorted(payload)
        if key not in ignored and payload[key] is not None
    )
    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    expected = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, check_hash):
        # Диагностика: логируем БЕЗ секретов — только имена полей, их значения
        # (кроме hash) и обе подписи, чтобы понять, что именно прислал виджет.
        fields = {k: v for k, v in payload.items() if k != "hash"}
        print(
            f"[SIGN MISMATCH] fields={fields!r} dcs={data_check_string!r}\n"
            f"  expected={expected}\n  received={check_hash}",
            flush=True,
        )
        return False, "Подпись Telegram не совпала"

    try:
        auth_date = int(payload.get("auth_date") or 0)
    except (TypeError, ValueError):
        return False, "Некорректная дата авторизации"
    if auth_date <= 0 or abs(time.time() - auth_date) > MAX_AUTH_AGE_SEC:
        return False, "Данные авторизации устарели — обновите страницу"

    try:
        telegram_id = int(payload.get("id") or 0)
    except (TypeError, ValueError):
        return False, "Некорректный telegram id"
    if telegram_id <= 0:
        return False, "Некорректный telegram id"

    return True, ""


def telegram_api(bot_token: str, method: str, payload: dict, timeout: int = 10):
    """Вызов Bot API. Возвращает (ok, result_dict, error_code, description)."""
    if not bot_token:
        return False, {}, 0, "no token"
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("ok")), body.get("result", {}), 0, ""
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        desc = body.get("description", str(exc))
        print(f"[WARN] telegram {method}: {exc.code} {desc}", flush=True)
        return False, {}, exc.code, desc
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] telegram {method}: {exc}", flush=True)
        return False, {}, 0, str(exc)


def send_telegram_message(bot_token: str, chat_id: int, text: str,
                          reply_markup: dict | None = None) -> tuple[bool, bool]:
    """Отправка сообщения. Возвращает (ok, blocked_by_user).

    При 403 (пользователь заблокировал бота) вызывающий код должен пометить
    пользователя blocked и больше не слать.
    """
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    ok, _, code, desc = telegram_api(bot_token, "sendMessage", payload)
    blocked = (code == 403) or ("blocked" in (desc or "").lower())
    if blocked:
        mark_user_blocked(chat_id)
    return ok, blocked


def mark_user_blocked(telegram_id: int) -> None:
    """Пометить пользователя заблокированным (403 от Telegram)."""
    try:
        with connect() as conn:
            conn.execute(
                "UPDATE users SET status='blocked', consent_messages=0, updated_at=? "
                "WHERE telegram_id=?",
                (utc_now(), telegram_id),
            )
            conn.commit()
        print(f"[INFO] user {telegram_id} marked blocked (403)", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] mark_user_blocked: {exc}", flush=True)


def unsubscribe_keyboard(telegram_id: int) -> dict:
    return {"inline_keyboard": [[
        {"text": "🔕 Отписаться от уведомлений", "callback_data": f"unsub:{telegram_id}"}
    ]]}


def subscribe_keyboard(telegram_id: int) -> dict:
    return {"inline_keyboard": [[
        {"text": "🔔 Подписаться на уведомления", "callback_data": f"sub:{telegram_id}"}
    ]]}


# ─────────────────────────── бизнес-логика ───────────────────────────

def user_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "email": row["email"],
        "role": row["role"],
        "status": row["status"],
        "source": row["source"],
        "telegram_id": row["telegram_id"],
        "telegram_username": row["telegram_username"],
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "photo_url": row["photo_url"],
        "notes": row["notes"],
        "client_id": (
            int(re.search(r"client_id=(\d+)", row["notes"] or "").group(1))
            if re.search(r"client_id=(\d+)", row["notes"] or "")
            else None
        ),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_login_at": row["last_login_at"],
        "consent_messages": bool(row["consent_messages"]) if "consent_messages" in row.keys() else False,
        "consent_at": row["consent_at"] if "consent_at" in row.keys() else None,
        "installation_id": row["installation_id"] if "installation_id" in row.keys() else None,
        "profile_slug": (row["telegram_username"] or ("tg" + str(row["id"]))),
        "profile_url": "/u/" + (row["telegram_username"] or ("tg" + str(row["id"]))),
        "balance_usd": float(row["balance_usd"] or 0),
        "hwm_usd": float(row["hwm_usd"] or 0),
        "bots_count": int(row["bots_count"] or 0),
    }


def register_telegram_user(payload: dict) -> dict:
    cfg = load_config()
    installation_id = normalize_installation_id(payload.get("installation_id"))
    ok, err = verify_telegram_payload(payload, cfg["bot_token"])
    if not ok:
        raise ValueError(err)

    telegram_id = int(payload["id"])
    username = (payload.get("username") or "").strip() or None
    first_name = (payload.get("first_name") or "").strip() or None
    last_name = (payload.get("last_name") or "").strip() or None
    photo_url = (payload.get("photo_url") or "").strip() or None
    consent = bool(payload.get("consent"))
    now = utc_now()

    with connect() as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()

        if existing:
            user_id = existing["id"]
            if installation_id:
                taken = conn.execute(
                    "SELECT id FROM users WHERE installation_id = ? AND id != ?",
                    (installation_id, user_id),
                ).fetchone()
                if taken:
                    raise ValueError("Эта установка уже привязана к другому Telegram-аккаунту")
            conn.execute(
                """UPDATE users SET telegram_username = COALESCE(?, telegram_username),
                                    first_name = COALESCE(?, first_name),
                                    last_name = COALESCE(?, last_name),
                                    photo_url = COALESCE(?, photo_url),
                                    last_login_at = ?, updated_at = ?,
                                    installation_id = COALESCE(?, installation_id),
                                    consent_messages = CASE WHEN ? THEN 1 ELSE consent_messages END,
                                    consent_at = CASE WHEN ? AND consent_at IS NULL THEN ? ELSE consent_at END
                   WHERE id = ?""",
                (username, first_name, last_name, photo_url, now, now,
                 installation_id, 1 if consent else 0, 1 if consent else 0, now, user_id),
            )
            already = True
        else:
            if installation_id:
                taken = conn.execute(
                    "SELECT id FROM users WHERE installation_id = ?", (installation_id,)
                ).fetchone()
                if taken:
                    raise ValueError("Эта установка уже привязана к другому Telegram-аккаунту")
            email = f"tg{telegram_id}@telegram.local"
            cur = conn.execute(
                """INSERT INTO users
                       (email, password_hash, role, created_at, updated_at,
                        telegram_id, telegram_username, first_name, last_name, photo_url,
                        status, source, last_login_at, registered_via,
                        consent_messages, consent_at, installation_id)
                   VALUES (?, '', 'buyer', ?, ?, ?, ?, ?, ?, ?, 'active', 'telegram', ?, 'telegram-widget',
                           ?, ?, ?)""",
                (email, now, now, telegram_id, username, first_name, last_name, photo_url, now,
                 1 if consent else 0, now if consent else None, installation_id),
            )
            user_id = int(cur.lastrowid)
            conn.execute(
                """INSERT INTO user_internal_accounts
                       (user_id, balance_usd, high_water_mark_usd, created_at, updated_at)
                   VALUES (?, 0, 0, ?, ?)
                   ON CONFLICT(user_id) DO NOTHING""",
                (user_id, now, now),
            )
            # Дублируем в legacy-модель clients (используется торговым ядром/будущей биллинг-логикой).
            gift = get_default_gift()
            try:
                cur = conn.execute(
                    """INSERT INTO clients
                           (email, password_hash, role, status, fee_pct, gift_usd,
                            telegram_chat_id, auto_resume, notes, created_at, updated_at)
                       VALUES (?, '', 'client', 'active', 10, ?, ?, 1, ?, ?, ?)""",
                    (email, gift, str(telegram_id), "Зарегистрирован через Telegram", now, now),
                )
                client_id = int(cur.lastrowid)
                conn.execute(
                    """INSERT INTO client_accounts
                           (client_id, balance_usd, cum_pnl_usd, hwm_pnl_usd, updated_at)
                       VALUES (?, ?, 0, 0, ?)
                       ON CONFLICT(client_id) DO NOTHING""",
                    (client_id, gift, now),
                )
                if gift > 0:
                    conn.execute(
                        """INSERT INTO ledger
                               (client_id, type, amount_usd, balance_after_usd,
                                cum_pnl_after_usd, reason, actor, idempotency_key, created_at)
                           VALUES (?, 'gift', ?, ?, 0, ?, 'registration', ?, ?)""",
                        (client_id, gift, gift, "Подарок при регистрации",
                         f"gift:client:{client_id}", now),
                    )
                conn.execute(
                    "UPDATE users SET notes = ? WHERE id = ?", (f"client_id={client_id}", user_id)
                )
            except sqlite3.Error as exc:
                print(f"[WARN] legacy clients: {exc}", flush=True)
            already = False

        conn.commit()
        row = conn.execute(
            """SELECT u.*, COALESCE(a.balance_usd, 0) AS balance_usd,
                      COALESCE(a.high_water_mark_usd, 0) AS hwm_usd,
                      (SELECT COUNT(*) FROM bots b WHERE b.user_id = u.id) AS bots_count
               FROM users u LEFT JOIN user_internal_accounts a ON a.user_id = u.id
               WHERE u.id = ?""",
            (user_id,),
        ).fetchone()

    user = user_row_to_dict(row)

    if not already and consent:
        slug = user.get("profile_slug") or ("tg" + str(user["id"]))
        send_telegram_message(
            cfg["bot_token"],
            telegram_id,
            "✅ Регистрация на торговой платформе завершена.\n"
            "Ваш аккаунт активен.\n\n"
            "Ваша страница: https://osdal.duckdns.org/u/" + slug + "\n"
            "Уведомления можно отключить кнопкой ниже в любой момент.",
            reply_markup=unsubscribe_keyboard(telegram_id),
        )

    return {"user": user, "already_registered": already}


def list_users(limit: int = 500) -> list:
    with connect() as conn:
        rows = conn.execute(
            """SELECT u.*, COALESCE(a.balance_usd, 0) AS balance_usd,
                      COALESCE(a.high_water_mark_usd, 0) AS hwm_usd,
                      (SELECT COUNT(*) FROM bots b WHERE b.user_id = u.id) AS bots_count
               FROM users u LEFT JOIN user_internal_accounts a ON a.user_id = u.id
               ORDER BY u.created_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
    index = load_billing_index()
    return [attach_license(user_row_to_dict(r), index) for r in rows]


def cleanup_orphan_accounts() -> int:
    """Удаляет client_accounts, у которых нет соответствующей записи в clients.

    Такие «сироты» остаются после неудачных/отменённых регистраций: счёт
    создаётся раньше, чем клиент, или клиент удаляется отдельно. На работу
    не влияют, но засоряют БД и мешают отладке. Вызывается при старте сервиса
    и после каждого удаления пользователя.
    """
    with connect() as conn:
        cur = conn.execute(
            """DELETE FROM client_accounts
               WHERE client_id NOT IN (SELECT id FROM clients)"""
        )
        removed = cur.rowcount
        conn.commit()
    return removed


def delete_user(user_id: int) -> dict:
    """Удаляет зарегистрированного пользователя и её платформенный счёт.

    Защита:
      * владелец платформы (role='owner') не удаляется;
      * пользователь с привязанными ботами не удаляется — сначала отвяжите ботов.
    Удаляются legacy-таблицы пользователя и его дубль в clients/client_accounts
    (client_id берём из notes или по email).
    """
    with connect() as conn:
        row = conn.execute(
            "SELECT id, email, role, notes FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if not row:
            raise LookupError("Пользователь не найден")
        if row["role"] == "owner":
            raise ValueError("Нельзя удалить владельца платформы")

        bots = conn.execute(
            "SELECT COUNT(*) FROM bots WHERE user_id = ?", (user_id,)
        ).fetchone()[0]
        if bots:
            raise ValueError(
                f"У пользователя {bots} ботов — сначала отвяжите их, затем удаляйте"
            )

        client_id = None
        match = re.search(r"client_id=(\d+)", row["notes"] or "")
        if match:
            client_id = int(match.group(1))
        else:
            client_row = conn.execute(
                "SELECT id FROM clients WHERE email = ?", (row["email"],)
            ).fetchone()
            if client_row:
                client_id = int(client_row["id"])

        conn.execute("DELETE FROM support_messages WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_internal_accounts WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM internal_transactions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if client_id:
            conn.execute("DELETE FROM ledger WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM client_accounts WHERE client_id = ?", (client_id,))
            conn.execute("DELETE FROM clients WHERE id = ?", (client_id,))
        conn.commit()

    # Подстраховка: убираем любые счета без клиента (в т.ч. от старых тестов).
    try:
        cleanup_orphan_accounts()
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] cleanup orphans: {exc}", flush=True)

    return {"deleted": True, "user_id": user_id, "client_id": client_id}


def stats() -> dict:
    with connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        tg = conn.execute("SELECT COUNT(*) FROM users WHERE telegram_id IS NOT NULL").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM users WHERE status = 'active'").fetchone()[0]
        blocked = conn.execute("SELECT COUNT(*) FROM users WHERE status = 'blocked'").fetchone()[0]
        today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?",
            (datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00"),),
        ).fetchone()[0]
        balance = conn.execute(
            "SELECT COALESCE(SUM(balance_usd), 0) FROM user_internal_accounts"
        ).fetchone()[0]
    return {
        "total": total,
        "telegram": tg,
        "active": active,
        "blocked": blocked,
        "registered_today": today,
        "total_balance_usd": round(float(balance), 4),
    }


def update_user_status(user_id: int, status: str) -> dict:
    if status not in STATUSES:
        raise ValueError("Недопустимый статус")
    with connect() as conn:
        existing = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not existing:
            raise LookupError("Пользователь не найден")
        conn.execute(
            "UPDATE users SET status = ?, updated_at = ? WHERE id = ?",
            (status, utc_now(), user_id),
        )
        conn.commit()
    return {"ok": True, "id": user_id, "status": status}


# ─────────────────── админ-доступ (cookie настроек / токен) ───────────────────

def _settings_password() -> str:
    return os.environ.get("SETTINGS_PASSWORD", "")


def _settings_admin_token() -> str:
    return os.environ.get("SETTINGS_ADMIN_TOKEN", "").strip()


def registration_admin_token() -> str:
    return os.environ.get("REGISTRATION_ADMIN_TOKEN", "").strip()


def admin_configured() -> bool:
    return bool(
        registration_admin_token() or _settings_password() or _settings_admin_token()
    )


def _settings_session_key() -> bytes | None:
    """Тот же ключ, что в artifacts/api-server/src/lib/settingsAuth.ts."""
    explicit = os.environ.get("SETTINGS_SESSION_SECRET", "").strip()
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()
    base = _settings_password() or _settings_admin_token()
    if not base:
        return None
    return hashlib.sha256(f"settings-session|{base}".encode("utf-8")).digest()


def _parse_cookies(header: str | None) -> dict:
    out = {}
    for part in str(header or "").split(";"):
        idx = part.find("=")
        if idx < 0:
            continue
        name = part[:idx].strip()
        if not name:
            continue
        raw = part[idx + 1:].strip()
        try:
            out[name] = unquote(raw)
        except Exception:  # noqa: BLE001
            out[name] = raw
    return out


def _valid_settings_session(cookie: str | None) -> bool:
    if not cookie:
        return False
    exp_raw, sep, sig = cookie.partition(".")
    if not sep or not sig:
        return False
    try:
        exp = int(exp_raw)
    except (TypeError, ValueError):
        return False
    if exp <= int(time.time()):
        return False
    key = _settings_session_key()
    if key is None:
        return False
    expected = base64.urlsafe_b64encode(
        hmac.new(key, str(exp).encode("utf-8"), hashlib.sha256).digest()
    ).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(sig, expected)


# ─────────────────────── PRO-биллинг: лицензии пользователей ───────────────────

def normalize_installation_id(value) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if not INSTALLATION_ID_RE.match(raw):
        raise ValueError("Некорректный installation_id")
    return raw


def billing_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(PRO_BILLING_DB, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _license_fields(pro_user: dict | None, installations: list) -> dict:
    paid_until = pro_user.get("paid_until") if pro_user else None
    active = False
    days_left_val = 0
    exp = _parse_utc(paid_until)
    if exp is not None:
        rem = (exp - datetime.now(timezone.utc)).total_seconds()
        if rem > 0:
            active = True
            days_left_val = max(1, int(math.ceil(rem / 86400.0)))
    active_inst = next(
        (i for i in installations if i.get("status") == "active"), None
    )
    return {
        "exists": bool(pro_user),
        "pro_user_id": pro_user.get("id") if pro_user else None,
        "paid_until": paid_until,
        "active": active,
        "days_left": days_left_val,
        "gift_usd": int(pro_user.get("gift_usd") or 0) if pro_user else 0,
        "paid_days_total": int(pro_user.get("paid_days_total") or 0) if pro_user else 0,
        "active_installation_id": (
            active_inst.get("installation_id") if active_inst else None
        ),
        "installations": installations,
    }


def load_billing_index() -> dict:
    """Снимок PRO-биллинга: пользователи (по tg/id) и установки."""
    index = {
        "users_by_tg": {},
        "users_by_id": {},
        "installs_by_user": {},
        "installs_by_inst": {},
        "available": False,
    }
    if not os.path.exists(PRO_BILLING_DB):
        return index
    try:
        conn = billing_connect()
    except sqlite3.Error as exc:
        print(f"[WARN] billing db open: {exc}", flush=True)
        return index
    try:
        users = conn.execute(
            "SELECT id, telegram_id, username, first_name, last_name, status, paid_until, created_at "
            "FROM users"
        ).fetchall()
        installs = conn.execute(
            "SELECT id, user_id, installation_id, device_name, app_version, status, "
            "activated_at, last_seen_at, revoked_at FROM installations ORDER BY id DESC"
        ).fetchall()
        paid_days = {}
        gifts = {}
        try:
            for r in conn.execute(
                "SELECT user_id, COALESCE(SUM(credited_days), 0) AS total FROM invoices "
                "WHERE status = 'paid' GROUP BY user_id"
            ):
                paid_days[int(r["user_id"])] = int(r["total"] or 0)
        except sqlite3.Error:
            pass
        try:
            for r in conn.execute("SELECT user_id, amount_usd FROM user_gifts"):
                gifts[int(r["user_id"])] = max(0, int(r["amount_usd"] or 0))
        except sqlite3.Error:
            pass
        index["available"] = True
    except sqlite3.Error as exc:
        print(f"[WARN] billing db read: {exc}", flush=True)
        return index
    finally:
        conn.close()

    for row in users:
        pro_id = int(row["id"])
        gift_usd = gifts.get(pro_id, 0)
        item = {
            "id": pro_id,
            "telegram_id": int(row["telegram_id"]),
            "username": row["username"],
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "status": row["status"],
            "paid_until": row["paid_until"],
            "gift_usd": gift_usd,
            "paid_days_total": paid_days.get(pro_id, 0) + gift_usd,
            "created_at": row["created_at"],
        }
        index["users_by_tg"][item["telegram_id"]] = item
        index["users_by_id"][item["id"]] = item

    for row in installs:
        item = {
            "id": int(row["id"]),
            "user_id": int(row["user_id"]),
            "installation_id": row["installation_id"],
            "device_name": row["device_name"],
            "app_version": row["app_version"],
            "status": row["status"],
            "activated_at": row["activated_at"],
            "last_seen_at": row["last_seen_at"],
            "revoked_at": row["revoked_at"],
        }
        index["installs_by_user"].setdefault(item["user_id"], []).append(item)
        index["installs_by_inst"][item["installation_id"]] = item
    return index


def _find_pro_user(index: dict, telegram_id, installation_id) -> dict | None:
    if telegram_id is not None:
        try:
            pro = index["users_by_tg"].get(int(telegram_id))
        except (TypeError, ValueError):
            pro = None
        if pro:
            return pro
    if installation_id:
        inst = index["installs_by_inst"].get(installation_id)
        if inst:
            return index["users_by_id"].get(inst["user_id"])
    return None


def attach_license(user: dict, index: dict) -> dict:
    pro = _find_pro_user(index, user.get("telegram_id"), user.get("installation_id"))
    inst_list = []
    if pro:
        inst_list = index["installs_by_user"].get(pro["id"], [])
    elif user.get("installation_id"):
        inst = index["installs_by_inst"].get(user["installation_id"])
        if inst:
            inst_list = [inst]
    license_info = _license_fields(pro, inst_list)
    reg_inst = user.get("installation_id")
    license_info["installation_bound"] = bool(
        reg_inst and any(
            i.get("installation_id") == reg_inst and i.get("status") == "active"
            for i in inst_list
        )
    )
    user["license"] = license_info
    return user


def _get_reg_user(user_id: int) -> dict:
    with connect() as conn:
        row = conn.execute(
            """SELECT u.*, COALESCE(a.balance_usd, 0) AS balance_usd,
                      COALESCE(a.high_water_mark_usd, 0) AS hwm_usd,
                      (SELECT COUNT(*) FROM bots b WHERE b.user_id = u.id) AS bots_count
               FROM users u LEFT JOIN user_internal_accounts a ON a.user_id = u.id
               WHERE u.id = ?""",
            (user_id,),
        ).fetchone()
    if not row:
        raise LookupError("Пользователь не найден")
    return user_row_to_dict(row)


def installation_status(installation_id: str) -> dict:
    """Публичный минимальный статус установки: регистрация и лицензия."""
    inst_id = normalize_installation_id(installation_id)
    if not inst_id:
        raise ValueError("Укажите installation_id")
    with connect() as conn:
        row = conn.execute(
            """SELECT u.*, COALESCE(a.balance_usd, 0) AS balance_usd,
                      COALESCE(a.high_water_mark_usd, 0) AS hwm_usd,
                      (SELECT COUNT(*) FROM bots b WHERE b.user_id = u.id) AS bots_count
               FROM users u LEFT JOIN user_internal_accounts a ON a.user_id = u.id
               WHERE u.installation_id = ? ORDER BY u.id DESC LIMIT 1""",
            (inst_id,),
        ).fetchone()
    user = user_row_to_dict(row) if row else None
    index = load_billing_index()
    pro = _find_pro_user(index, user.get("telegram_id") if user else None, inst_id)
    inst_list = []
    if pro:
        inst_list = index["installs_by_user"].get(pro["id"], [])
    else:
        inst = index["installs_by_inst"].get(inst_id)
        if inst:
            inst_list = [inst]
    lic = _license_fields(pro, inst_list)
    return {
        "installation_id": inst_id,
        "registered": bool(user),
        "user": {
            "telegram_id": user["telegram_id"],
            "telegram_username": user["telegram_username"],
            "first_name": user["first_name"],
            "last_name": user["last_name"],
            "status": user["status"],
            "registered_at": user["created_at"],
        } if user else None,
        "license": {
            "active": lic["active"],
            "paid_until": lic["paid_until"],
            "days_left": lic["days_left"],
            "installation_bound": any(
                i.get("installation_id") == inst_id and i.get("status") == "active"
                for i in inst_list
            ),
        },
    }


_PRO_ADMIN_TOKEN_CACHE = {"value": None, "mtime": None}


def pro_billing_admin_token() -> str:
    env_token = os.environ.get("PRO_BILLING_ADMIN_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        mtime = os.path.getmtime(PRO_BILLING_ENV)
    except OSError:
        return ""
    if (
        _PRO_ADMIN_TOKEN_CACHE["value"] is not None
        and _PRO_ADMIN_TOKEN_CACHE["mtime"] == mtime
    ):
        return _PRO_ADMIN_TOKEN_CACHE["value"]
    value = ""
    try:
        with open(PRO_BILLING_ENV, "r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s.startswith("PRO_BILLING_ADMIN_TOKEN="):
                    value = s.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    except OSError:
        value = ""
    _PRO_ADMIN_TOKEN_CACHE["value"] = value
    _PRO_ADMIN_TOKEN_CACHE["mtime"] = mtime
    return value


def pro_billing_request(method: str, path: str, body: dict | None = None,
                        timeout: int = 15) -> tuple[int, dict]:
    token = pro_billing_admin_token()
    if not token:
        raise RuntimeError("PRO_BILLING_ADMIN_TOKEN не настроен")
    data = None
    if method != "GET":
        data = json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{PRO_BILLING_URL}{path}",
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "X-Admin-Token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw or "{}")
            except json.JSONDecodeError:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw or "{}")
        except json.JSONDecodeError:
            payload = {"error": raw}
        return exc.code, payload
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"pro-billing недоступен: {exc}") from exc


def ensure_billing_user(reg_user: dict) -> int:
    """Возвращает id пользователя в billing.db, создавая запись при отсутствии."""
    try:
        tg_id = int(reg_user["telegram_id"])
    except (TypeError, KeyError, ValueError):
        raise ValueError("У пользователя нет Telegram ID — вход через Telegram не выполнен")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = billing_connect()
    try:
        row = conn.execute(
            "SELECT id FROM users WHERE telegram_id = ?", (tg_id,)
        ).fetchone()
        if row:
            return int(row["id"])
        try:
            cur = conn.execute(
                """INSERT INTO users
                       (telegram_id, username, first_name, last_name, photo_url, status,
                        created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (
                    tg_id,
                    reg_user.get("telegram_username"),
                    reg_user.get("first_name"),
                    reg_user.get("last_name"),
                    reg_user.get("photo_url"),
                    now,
                    now,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM users WHERE telegram_id = ?", (tg_id,)
            ).fetchone()
            if row:
                return int(row["id"])
            raise
    finally:
        conn.close()


def grant_user_license(user_id: int, days, note: str = "") -> dict:
    msg_days = "Количество дней — целое число от 1 до 3650"
    if isinstance(days, bool):
        raise ValueError(msg_days)
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        raise ValueError(msg_days)
    if days_int < 1 or days_int > 3650:
        raise ValueError(msg_days)
    reg = _get_reg_user(user_id)
    pro_id = ensure_billing_user(reg)
    status, data = pro_billing_request(
        "POST",
        f"/admin/users/{pro_id}/grant",
        {"days": days_int, "note": (note or "").strip()[:200]},
    )
    if status != 200 or not data.get("ok"):
        msg = data.get("message") or data.get("error") or f"pro-billing HTTP {status}"
        raise RuntimeError(f"Не удалось выдать лицензию: {msg}")
    index = load_billing_index()
    updated = attach_license(_get_reg_user(user_id), index)
    return {"ok": True, "user": updated, "license": updated["license"]}


def unbind_user_license(user_id: int) -> dict:
    reg = _get_reg_user(user_id)
    index = load_billing_index()
    pro = _find_pro_user(index, reg.get("telegram_id"), reg.get("installation_id"))
    if not pro:
        raise LookupError("У пользователя ещё нет аккаунта в PRO-биллинге")
    status, data = pro_billing_request(
        "POST", f"/admin/users/{pro['id']}/unbind-license", {}
    )
    if status == 404:
        raise LookupError("Нет активной привязанной установки")
    if status != 200 or not data.get("ok"):
        msg = data.get("message") or data.get("error") or f"pro-billing HTTP {status}"
        raise RuntimeError(f"Не удалось отвязать лицензию: {msg}")
    index = load_billing_index()
    updated = attach_license(_get_reg_user(user_id), index)
    return {"ok": True, "user": updated, "license": updated["license"]}


def set_user_gift(user_id: int, amount_usd, note: str = "") -> dict:
    msg_amount = "Сумма — целое число долларов от 0 до 3650"
    if isinstance(amount_usd, bool) or amount_usd is None:
        raise ValueError(msg_amount)
    if isinstance(amount_usd, float):
        if not amount_usd.is_integer():
            raise ValueError(msg_amount)
        amount_usd = int(amount_usd)
    try:
        amount = int(str(amount_usd).strip()) if isinstance(amount_usd, str) else int(amount_usd)
    except (TypeError, ValueError):
        raise ValueError(msg_amount)
    if amount < 0 or amount > 3650:
        raise ValueError(msg_amount)
    reg = _get_reg_user(user_id)
    pro_id = ensure_billing_user(reg)
    status, data = pro_billing_request(
        "POST",
        f"/admin/users/{pro_id}/gift",
        {"amount_usd": amount, "note": (note or "").strip()[:200]},
    )
    if status != 200 or not data.get("ok"):
        msg = data.get("message") or data.get("error") or f"pro-billing HTTP {status}"
        raise RuntimeError(f"Не удалось назначить подаренную оплату: {msg}")
    index = load_billing_index()
    updated = attach_license(_get_reg_user(user_id), index)
    return {"ok": True, "user": updated, "license": updated["license"]}


# ─────────────────────── Связь клиент ↔ администратор через бота ──────────────

def parse_support_chat_id(raw) -> int | None:
    s = str(raw if raw is not None else "").strip()
    if not s:
        return None
    if not re.fullmatch(r"-?\d{4,20}", s):
        raise ValueError("chat_id должен быть числом (например, 123456789)")
    val = int(s)
    if val == 0:
        return None
    return val


def _read_support_config_file() -> dict:
    try:
        with open(SUPPORT_CONFIG_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] не удалось прочитать {SUPPORT_CONFIG_PATH}: {exc}", flush=True)
        return {}


def support_admin_chat_id() -> tuple[int | None, str]:
    env_raw = (os.environ.get("SUPPORT_ADMIN_CHAT_ID") or "").strip()
    if env_raw:
        try:
            return parse_support_chat_id(env_raw), "env"
        except ValueError:
            pass
    cfg = _read_support_config_file()
    raw = cfg.get("admin_chat_id")
    if raw in (None, ""):
        return None, "none"
    try:
        return parse_support_chat_id(raw), "file"
    except ValueError:
        return None, "invalid"


def save_support_config(admin_chat_id: int | None) -> None:
    cfg = _read_support_config_file()
    if admin_chat_id is None:
        cfg.pop("admin_chat_id", None)
    else:
        cfg["admin_chat_id"] = int(admin_chat_id)
    os.makedirs(os.path.dirname(SUPPORT_CONFIG_PATH), exist_ok=True)
    tmp = SUPPORT_CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, SUPPORT_CONFIG_PATH)


def support_settings_view() -> dict:
    chat_id, source = support_admin_chat_id()
    cfg = load_config()
    return {
        "admin_chat_id": str(chat_id) if chat_id else "",
        "configured": bool(chat_id),
        "source": source,
        "env_override": source == "env",
        "bot_username": cfg["bot_username"],
        "bot_ready": bool(cfg["bot_token"] and cfg["bot_username"]),
    }


def _support_send_telegram(chat_id: int, text: str) -> tuple[bool, str | None]:
    cfg = load_config()
    token = cfg["bot_token"]
    if not token:
        return False, "bot_not_configured"
    ok, _, code, desc = telegram_api(token, "sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })
    if ok:
        return True, None
    if code == 403 or "blocked" in (desc or "").lower():
        return False, "bot_blocked"
    return False, f"telegram_error:{code or 0}:{(desc or '')[:160]}"


def _support_clean_text(raw) -> str:
    text = str(raw if raw is not None else "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError("Введите сообщение")
    if len(text) > SUPPORT_MAX_LEN:
        raise ValueError(f"Сообщение слишком длинное (максимум {SUPPORT_MAX_LEN} символов)")
    return text


def _support_user_min(user) -> dict:
    keys = user.keys()
    return {
        "id": user["id"],
        "telegram_id": user["telegram_id"],
        "telegram_username": user["telegram_username"],
        "first_name": user["first_name"],
        "last_name": user["last_name"],
        "status": user["status"],
        "installation_id": user["installation_id"] if "installation_id" in keys else None,
    }


def _support_message_dict(row) -> dict:
    return {
        "id": row["id"],
        "direction": row["direction"],
        "message": row["message"],
        "created_at": row["created_at"],
        "telegram_delivered": bool(row["telegram_delivered"]),
        "telegram_error": row["telegram_error"],
        "admin_read": bool(row["admin_read_at"]),
        "client_read": bool(row["client_read_at"]),
    }


def _support_user_by_installation(installation_id_raw):
    inst_id = normalize_installation_id(installation_id_raw)
    if not inst_id:
        raise ValueError("Укажите installation_id")
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE installation_id = ?", (inst_id,)
        ).fetchone()
    if not row:
        raise PermissionError("registration_required")
    if (row["status"] or "") != "active":
        raise PermissionError("account_blocked")
    return row


def _support_thread_payload(user_id: int, mark_client_read: bool = False,
                            mark_admin_read: bool = False) -> dict:
    now = utc_now()
    with connect() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            raise LookupError("Пользователь не найден")
        if mark_client_read:
            conn.execute(
                "UPDATE support_messages SET client_read_at = ? "
                "WHERE user_id = ? AND direction = 'admin' AND client_read_at IS NULL",
                (now, user_id),
            )
        if mark_admin_read:
            conn.execute(
                "UPDATE support_messages SET admin_read_at = ? "
                "WHERE user_id = ? AND direction = 'client' AND admin_read_at IS NULL",
                (now, user_id),
            )
        conn.commit()
        rows = conn.execute(
            """SELECT * FROM (
                   SELECT * FROM support_messages WHERE user_id = ?
                   ORDER BY id DESC LIMIT 300
               ) ORDER BY id ASC""",
            (user_id,),
        ).fetchall()
        unread_admin = conn.execute(
            "SELECT COUNT(*) FROM support_messages "
            "WHERE user_id = ? AND direction = 'client' AND admin_read_at IS NULL",
            (user_id,),
        ).fetchone()[0]
        unread_client = conn.execute(
            "SELECT COUNT(*) FROM support_messages "
            "WHERE user_id = ? AND direction = 'admin' AND client_read_at IS NULL",
            (user_id,),
        ).fetchone()[0]
    user_dict = _support_user_min(user)
    user_dict["profile_slug"] = user["telegram_username"] or ("tg" + str(user["id"]))
    return {
        "user": user_dict,
        "messages": [_support_message_dict(r) for r in rows],
        "unread_admin": int(unread_admin),
        "unread_client": int(unread_client),
    }


def support_client_thread(installation_id_raw, mark_read: bool = False) -> dict:
    user = _support_user_by_installation(installation_id_raw)
    data = _support_thread_payload(int(user["id"]), mark_client_read=mark_read)
    return {"ok": True, **data}


def support_client_send(installation_id_raw, raw_text) -> dict:
    user = _support_user_by_installation(installation_id_raw)
    text = _support_clean_text(raw_text)
    user_id = int(user["id"])
    inst_id = user["installation_id"]
    tg_id = user["telegram_id"]
    if not tg_id:
        raise PermissionError("registration_required")

    cutoff = datetime.now(timezone.utc).timestamp() - SUPPORT_RATE_WINDOW_SEC
    cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with connect() as conn:
        recent = conn.execute(
            "SELECT COUNT(*) FROM support_messages "
            "WHERE user_id = ? AND direction = 'client' AND created_at >= ?",
            (user_id, cutoff_iso),
        ).fetchone()[0]
    if recent >= SUPPORT_RATE_LIMIT:
        raise RuntimeError("rate_limited")

    now = utc_now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO support_messages
                   (user_id, installation_id, telegram_id, direction, message, created_at)
               VALUES (?, ?, ?, 'client', ?, ?)""",
            (user_id, inst_id, tg_id, text, now),
        )
        msg_id = int(cur.lastrowid)
        conn.commit()

    delivered = False
    err = None
    admin_chat, _src = support_admin_chat_id()
    if not admin_chat:
        err = "admin_chat_not_configured"
    else:
        uname = (user["telegram_username"] or "").strip()
        full_name = " ".join(
            p for p in [(user["first_name"] or "").strip(), (user["last_name"] or "").strip()] if p
        )
        label = f"@{html.escape(uname)}" if uname else f"tg{int(tg_id)}"
        who = label + (f" · {html.escape(full_name)}" if full_name else "")
        admin_text = (
            "💬 <b>Сообщение от клиента</b>\n"
            f"{who} · tg<code>{int(tg_id)}</code>\n"
            f"Установка: <code>{html.escape(str(inst_id or ''))}</code>\n\n"
            f"{html.escape(text)}\n\n"
            "<i>Ответьте в дашборде: /users → Сообщения</i>"
        )
        ok, send_err = _support_send_telegram(int(admin_chat), admin_text)
        delivered = ok
        err = send_err
        with connect() as conn:
            conn.execute(
                "UPDATE support_messages SET telegram_delivered = ?, telegram_error = ? WHERE id = ?",
                (1 if delivered else 0, err, msg_id),
            )
            conn.commit()
    with connect() as conn:
        row = conn.execute("SELECT * FROM support_messages WHERE id = ?", (msg_id,)).fetchone()
    return {
        "ok": True,
        "message": _support_message_dict(row),
        "delivered_to_admin": delivered,
        "delivery_error": err,
    }


def support_threads() -> list:
    with connect() as conn:
        rows = conn.execute(
            """SELECT m.user_id, MAX(m.id) AS last_id,
                      SUM(CASE WHEN m.direction = 'client' AND m.admin_read_at IS NULL
                               THEN 1 ELSE 0 END) AS unread
               FROM support_messages m
               GROUP BY m.user_id
               ORDER BY last_id DESC"""
        ).fetchall()
        out = []
        for r in rows:
            user = conn.execute("SELECT * FROM users WHERE id = ?", (r["user_id"],)).fetchone()
            if not user:
                continue
            last = conn.execute(
                "SELECT * FROM support_messages WHERE id = ?", (r["last_id"],)
            ).fetchone()
            item = _support_user_min(user)
            item["user_id"] = int(user["id"])
            item["profile_slug"] = user["telegram_username"] or ("tg" + str(user["id"]))
            item["unread"] = int(r["unread"] or 0)
            item["last_message"] = _support_message_dict(last) if last else None
            out.append(item)
    return out


def support_admin_thread(user_id: int) -> dict:
    with connect() as conn:
        user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        raise LookupError("Пользователь не найден")
    data = _support_thread_payload(user_id, mark_admin_read=True)
    return {"ok": True, **data}


def support_admin_reply(user_id: int, raw_text) -> dict:
    text = _support_clean_text(raw_text)
    with connect() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        raise LookupError("Пользователь не найден")
    if (user["status"] or "") != "active":
        raise ValueError(f"Пользователь заблокирован (статус {user['status']})")
    tg_id = user["telegram_id"]
    if not tg_id:
        raise ValueError("У пользователя нет Telegram ID — ответ через бота невозможен")
    now = utc_now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO support_messages
                   (user_id, installation_id, telegram_id, direction, message,
                    admin_read_at, created_at)
               VALUES (?, ?, ?, 'admin', ?, ?, ?)""",
            (user_id, user["installation_id"], int(tg_id), text, now, now),
        )
        msg_id = int(cur.lastrowid)
        conn.commit()
    reply_text = (
        "💬 <b>Ответ администратора</b>\n\n"
        f"{html.escape(text)}\n\n"
        "<i>Это сообщение отправлено через официального бота. "
        "Ответить можно в приложении.</i>"
    )
    ok, err = _support_send_telegram(int(tg_id), reply_text)
    with connect() as conn:
        conn.execute(
            "UPDATE support_messages SET telegram_delivered = ?, telegram_error = ? WHERE id = ?",
            (1 if ok else 0, err, msg_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM support_messages WHERE id = ?", (msg_id,)).fetchone()
    return {
        "ok": True,
        "delivered": ok,
        "delivery_error": err,
        "message": _support_message_dict(row),
    }


def support_send_test() -> tuple[bool, str | None]:
    chat_id, _src = support_admin_chat_id()
    if not chat_id:
        return False, "admin_chat_not_configured"
    return _support_send_telegram(
        int(chat_id),
        "✅ Тест уведомлений: сообщения клиентов из приложения будут приходить сюда. "
        "Ответы отправляйте в дашборде (/users → Сообщения).",
    )


# ───────────────────────────── HTTP-слой ─────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "RegistrationService/1.0"
    protocol_version = "HTTP/1.1"

    # --- helpers ---
    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, x-admin-token, X-Registration-Admin, Authorization",
        )

    def _is_admin(self) -> bool:
        token = registration_admin_token()
        if token:
            got = (self.headers.get("X-Registration-Admin") or "").strip()
            if got and hmac.compare_digest(got, token):
                return True
        cookies = _parse_cookies(self.headers.get("Cookie"))
        return _valid_settings_session(cookies.get("settings_session"))

    def _require_admin(self) -> bool:
        if not admin_configured():
            self._json(503, {
                "error": "Админ-доступ сервиса регистрации не настроен",
                "code": "admin_not_configured",
            })
            return False
        if not self._is_admin():
            self._json(401, {
                "error": "Требуется вход в настройки",
                "code": "admin_auth_required",
            })
            return False
        return True

    def _json(self, code: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) > 64 * 1024:
            raise ValueError("Слишком большой запрос")
        return json.loads(raw.decode("utf-8") or "{}")

    def log_message(self, fmt, *args):  # компактный лог
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}", flush=True)

    # --- verbовки ---
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path in ("/health", "/registration/health"):
                return self._json(200, {"ok": True, "service": "registration"})

            if path == "/registration/widget.js":
                js_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "widget.js")
                with open(js_path, "rb") as fh:
                    body = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/registration/config":
                cfg = load_config()
                return self._json(200, {
                    "ready": bool(cfg["bot_token"] and cfg["bot_username"]),
                    "bot_username": cfg["bot_username"],
                    "bot_name": cfg["bot_name"],
                    "platform": "OSDAL Scalper",
                })

            if path == "/registration/status":
                qs = parse_qs(parsed.query)
                raw_inst = (qs.get("installation_id") or qs.get("install") or [""])[0]
                try:
                    inst_id = normalize_installation_id(raw_inst)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                if not inst_id:
                    return self._json(400, {"error": "Укажите installation_id"})
                return self._json(200, installation_status(inst_id))

            if path == "/registration/settings":
                if not self._require_admin():
                    return
                return self._json(200, {"default_gift_usd": get_default_gift()})

            # Ключи Binance: ?slug=<username|tgID|userID>&tg=<telegram_id>
            if path == "/registration/keys":
                qs = parse_qs(parsed.query)
                slug = (qs.get("slug") or [""])[0]
                try:
                    tg = int((qs.get("tg") or ["0"])[0])
                except (TypeError, ValueError):
                    tg = 0
                profile = get_profile(slug) if slug else None
                if not profile:
                    return self._json(404, {"error": "Пользователь не найден"})
                # Подтверждение: либо Telegram ID из виджета, либо админ-доступ.
                is_admin = self._is_admin()
                if not is_admin and (not tg or str(tg) != str(profile.get("telegram_id"))):
                    return self._json(403, {"error": "Нужно подтверждение Telegram"})
                with connect() as conn:
                    prow = conn.execute(
                        "SELECT notes FROM users WHERE id = ?", (profile["id"],)
                    ).fetchone()
                m = re.search(r"client_id=(\d+)", (prow["notes"] if prow else "") or "")
                client_id = int(m.group(1)) if m else None
                if not client_id:
                    return self._json(404, {"error": "Клиентский счёт не найден"})
                key = get_client_key(client_id, reveal=True)
                return self._json(200, {
                    "profile": {"name": profile["name"], "username": profile["username"]},
                    "key": key,
                    "canEdit": True,
                })

            if path == "/registration/stats":
                if not self._require_admin():
                    return
                return self._json(200, stats())

            if path == "/registration/users":
                if not self._require_admin():
                    return
                qs = parse_qs(parsed.query)
                try:
                    limit = min(int(qs.get("limit", ["500"])[0]), 2000)
                except (TypeError, ValueError):
                    limit = 500
                return self._json(200, {"users": list_users(limit)})

            if path == "/registration/support/thread":
                qs = parse_qs(parsed.query)
                inst_raw = (qs.get("installation_id") or qs.get("install") or [""])[0]
                mark_read = (qs.get("mark_read") or [""])[0].lower() in ("1", "true", "yes")
                try:
                    return self._json(200, support_client_thread(inst_raw, mark_read=mark_read))
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                except PermissionError as exc:
                    code = str(exc)
                    msg = (
                        "Связь с администратором доступна после регистрации через Telegram."
                        if code == "registration_required"
                        else "Аккаунт Telegram заблокирован — связь недоступна."
                    )
                    return self._json(403, {"error": code, "message": msg})

            if path == "/registration/support/threads":
                if not self._require_admin():
                    return
                return self._json(200, {"threads": support_threads()})

            m = re.fullmatch(r"/registration/support/threads/(\d+)", path)
            if m:
                if not self._require_admin():
                    return
                try:
                    return self._json(200, support_admin_thread(int(m.group(1))))
                except LookupError as exc:
                    return self._json(404, {"error": str(exc)})

            if path == "/registration/support/settings":
                if not self._require_admin():
                    return
                return self._json(200, support_settings_view())

            # публичный профиль (JSON)
            if path.startswith("/registration/profile/"):
                slug = path[len("/registration/profile/"):].strip("/")
                prof = get_profile(slug)
                if prof is None:
                    return self._json(404, {"error": "Пользователь не найден"})
                with connect() as conn:
                    prow = conn.execute(
                        "SELECT notes FROM users WHERE id = ?", (prof["id"],)
                    ).fetchone()
                mm = re.search(r"client_id=(\d+)", (prow["notes"] if prow else "") or "")
                cid = int(mm.group(1)) if mm else None
                prof["client_id"] = cid
                prof["key"] = get_client_key(cid) if cid else None
                prof["positions"] = get_positions(cid) if cid else []
                return self._json(200, prof)

            # страница пользователя /u/<slug>
            if path.startswith("/u/"):
                slug = path[len("/u/"):].strip("/")
                if not slug:
                    return self._json(400, {"error": "Укажите пользователя"})
                prof = get_profile(slug)
                if prof:
                    with connect() as _conn:
                        _prow = _conn.execute(
                            "SELECT notes FROM users WHERE id = ?", (prof["id"],)
                        ).fetchone()
                    _m = re.search(r"client_id=(\d+)", (_prow["notes"] if _prow else "") or "")
                    prof["client_id"] = int(_m.group(1)) if _m else None
                    prof["key"] = get_client_key(prof["client_id"]) if prof["client_id"] else None
                    prof["positions"] = get_positions(prof["client_id"]) if prof["client_id"] else []
                html = render_profile_html(prof, slug)
                body = html.encode("utf-8")
                self.send_response(200 if prof else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return

            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": str(exc)})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/registration/keys":
                body = self._read_json()
                try:
                    client_id = int(body.get("client_id") or 0)
                    tg = int(body.get("telegram_id") or 0)
                except (TypeError, ValueError):
                    return self._json(400, {"error": "Некорректный client_id/telegram_id"})
                if client_id <= 0:
                    return self._json(400, {"error": "Некорректный client_id"})
                # Подтверждение: Telegram ID должен совпадать с владельцем счёта.
                with connect() as conn:
                    prow = conn.execute(
                        "SELECT telegram_id FROM users WHERE notes LIKE ?",
                        (f"%client_id={client_id}%",),
                    ).fetchone()
                is_admin = self._is_admin()
                if not is_admin and (not prow or not tg or str(tg) != str(prow["telegram_id"])):
                    return self._json(403, {"error": "Нужно подтверждение Telegram"})
                try:
                    res = save_client_key(
                        client_id,
                        str(body.get("apiKey") or ""),
                        str(body.get("apiSecret") or ""),
                        str(body.get("label") or ""),
                        bool(body.get("ipWhitelisted", True)),
                    )
                except (ValueError, RuntimeError) as exc:
                    return self._json(400, {"error": str(exc)})

                # Проверяем ключи на бирже и уведомляем клиента в Telegram.
                key_ok, key_msg = verify_binance_keys(
                    str(body.get("apiKey") or ""), str(body.get("apiSecret") or "")
                )
                cfg = load_config()
                chat_id = prow["telegram_id"] if prow else 0
                sent = False
                if chat_id:
                    sent, _blocked = send_telegram_message(cfg["bot_token"], int(chat_id), key_msg)
                return self._json(200, {
                    "ok": True,
                    **res,
                    "keysValid": key_ok,
                    "checkMessage": key_msg,
                    "notified": sent,
                })

            if path == "/registration/telegram":
                payload = self._read_json()
                try:
                    result = register_telegram_user(payload)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, {"ok": True, **result})

            if path == "/registration/support/message":
                body = self._read_json()
                inst_raw = body.get("installation_id") or body.get("install") or ""
                try:
                    res = support_client_send(inst_raw, body.get("text"))
                    return self._json(200, res)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                except PermissionError as exc:
                    code = str(exc)
                    msg = (
                        "Связь с администратором доступна после регистрации через Telegram."
                        if code == "registration_required"
                        else "Аккаунт Telegram заблокирован — связь недоступна."
                    )
                    return self._json(403, {"error": code, "message": msg})
                except RuntimeError as exc:
                    if str(exc) == "rate_limited":
                        return self._json(429, {
                            "error": "rate_limited",
                            "message": "Слишком много сообщений — попробуйте через несколько минут.",
                        })
                    raise

            m = re.fullmatch(r"/registration/support/threads/(\d+)/reply", path)
            if m:
                if not self._require_admin():
                    return
                body = self._read_json()
                try:
                    res = support_admin_reply(int(m.group(1)), body.get("text"))
                    return self._json(200, res)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                except LookupError as exc:
                    return self._json(404, {"error": str(exc)})

            if path == "/registration/support/settings/test":
                if not self._require_admin():
                    return
                ok, err = support_send_test()
                return self._json(200 if ok else 400, {
                    "ok": ok,
                    "error": err,
                    "message": "Тестовое сообщение отправлено" if ok else "Не удалось отправить тестовое сообщение",
                })

            if path == "/registration/notify":
                if not self._require_admin():
                    return
                body = self._read_json()
                tg_id = body.get("telegram_id")
                text = (body.get("text") or "").strip()
                if not tg_id or not text:
                    return self._json(400, {"error": "Нужны telegram_id и text"})
                ok, status = notify_user(int(tg_id), text)
                return self._json(200 if ok else 400, {"ok": ok, "status": status})

            if path == "/registration/broadcast":
                if not self._require_admin():
                    return
                body = self._read_json()
                text = (body.get("text") or "").strip()
                if not text:
                    return self._json(400, {"error": "Нужен text"})
                result = notify_all(text)
                return self._json(200, {"ok": True, **result})

            parts = path.split("/")
            if (
                len(parts) == 6
                and parts[1] == "registration"
                and parts[2] == "users"
                and parts[4] == "license"
                and parts[5] in ("grant", "unbind", "gift")
            ):
                if not self._require_admin():
                    return
                try:
                    uid = int(parts[3])
                except ValueError:
                    return self._json(400, {"error": "Некорректный id пользователя"})
                if parts[5] == "grant":
                    body = self._read_json()
                    try:
                        res = grant_user_license(
                            uid, body.get("days", 0), str(body.get("note") or "")
                        )
                    except ValueError as exc:
                        return self._json(400, {"error": str(exc)})
                    except LookupError as exc:
                        return self._json(404, {"error": str(exc)})
                    except RuntimeError as exc:
                        return self._json(502, {"error": str(exc)})
                    return self._json(200, res)
                if parts[5] == "gift":
                    body = self._read_json()
                    try:
                        res = set_user_gift(
                            uid,
                            body.get("amount_usd", 0),
                            str(body.get("note") or ""),
                        )
                    except ValueError as exc:
                        return self._json(400, {"error": str(exc)})
                    except LookupError as exc:
                        return self._json(404, {"error": str(exc)})
                    except RuntimeError as exc:
                        return self._json(502, {"error": str(exc)})
                    return self._json(200, res)
                try:
                    res = unbind_user_license(uid)
                except LookupError as exc:
                    return self._json(404, {"error": str(exc)})
                except RuntimeError as exc:
                    return self._json(502, {"error": str(exc)})
                return self._json(200, res)

            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": str(exc)})

    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/registration/keys":
                body = self._read_json()
                try:
                    client_id = int(body.get("client_id") or 0)
                    tg = int(body.get("telegram_id") or 0)
                except (TypeError, ValueError):
                    return self._json(400, {"error": "Некорректный client_id/telegram_id"})
                with connect() as conn:
                    prow = conn.execute(
                        "SELECT telegram_id FROM users WHERE notes LIKE ?",
                        (f"%client_id={client_id}%",),
                    ).fetchone()
                is_admin = self._is_admin()
                if not is_admin and (not prow or not tg or str(tg) != str(prow["telegram_id"])):
                    return self._json(403, {"error": "Нужно подтверждение Telegram"})
                delete_client_key(client_id)
                return self._json(200, {"ok": True, "deleted": True})

            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "registration" and parts[2] == "users":
                if not self._require_admin():
                    return
                try:
                    res = delete_user(int(parts[3]))
                except LookupError as exc:
                    return self._json(404, {"error": str(exc)})
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, {"ok": True, **res})
            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": str(exc)})

    def do_PATCH(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/registration/settings":
                if not self._require_admin():
                    return
                body = self._read_json()
                try:
                    gift = set_default_gift(body.get("default_gift_usd", 0))
                except (TypeError, ValueError) as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, {"ok": True, "default_gift_usd": gift})

            if path == "/registration/support/settings":
                if not self._require_admin():
                    return
                body = self._read_json()
                try:
                    chat_id = parse_support_chat_id(body.get("admin_chat_id"))
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                save_support_config(chat_id)
                return self._json(200, {"ok": True, **support_settings_view()})

            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "registration" and parts[2] == "users":
                if not self._require_admin():
                    return
                body = self._read_json()
                try:
                    res = update_user_status(int(parts[3]), str(body.get("status") or ""))
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                except LookupError as exc:
                    return self._json(404, {"error": str(exc)})
                return self._json(200, res)
            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": str(exc)})


def handle_update(update: dict) -> None:
    """Обработка одного апдейта от Telegram (polling)."""
    cfg = load_config()
    token = cfg["bot_token"]
    if not token:
        return

    # --- callback_query (кнопки inline) ---
    cq = update.get("callback_query")
    if cq:
        data = (cq.get("data") or "").strip()
        from_id = (cq.get("from") or {}).get("id")
        cq_id = cq.get("id")
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if data.startswith("unsub:") or data.startswith("sub:"):
            try:
                target_id = int(data.split(":", 1)[1])
            except (ValueError, IndexError):
                target_id = None
            if target_id is not None and from_id == target_id:
                new_consent = 1 if data.startswith("sub:") else 0
                with connect() as conn:
                    conn.execute(
                        "UPDATE users SET consent_messages=?, updated_at=? WHERE telegram_id=?",
                        (new_consent, utc_now(), target_id),
                    )
                    conn.commit()
                if new_consent:
                    text = "🔔 Вы снова подписаны на уведомления."
                    kb = unsubscribe_keyboard(target_id)
                else:
                    text = "🔕 Вы отписаны от уведомлений. Нажмите кнопку, чтобы подписаться снова."
                    kb = subscribe_keyboard(target_id)
                telegram_api(token, "answerCallbackQuery", {"callback_query_id": cq_id, "text": text[:200]})
                if chat_id:
                    telegram_api(token, "sendMessage", {
                        "chat_id": chat_id, "text": text, "reply_markup": kb,
                    })
            else:
                telegram_api(token, "answerCallbackQuery", {
                    "callback_query_id": cq_id, "text": "Нельзя изменить чужую подписку", "show_alert": True,
                })
        return

    # --- message ---
    msg = update.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    tg_id = from_user.get("id")
    if not (chat_id and tg_id and text):
        return

    if text.startswith("/start"):
        with connect() as conn:
            row = conn.execute(
                "SELECT status, consent_messages FROM users WHERE telegram_id=?", (tg_id,)
            ).fetchone()
        if row and row["status"] == "active":
            if row["consent_messages"]:
                telegram_api(token, "sendMessage", {
                    "chat_id": chat_id,
                    "text": "Вы зарегистрированы и подписаны на уведомления.",
                    "reply_markup": unsubscribe_keyboard(tg_id),
                })
            else:
                telegram_api(token, "sendMessage", {
                    "chat_id": chat_id,
                    "text": "Вы зарегистрированы, но уведомления отключены.",
                    "reply_markup": subscribe_keyboard(tg_id),
                })
        else:
            telegram_api(token, "sendMessage", {
                "chat_id": chat_id,
                "text": "Чтобы зарегистрироваться, откройте страницу: https://osdal.duckdns.org/scalper-register/",
            })
    elif text.startswith("/stop") or text.startswith("/unsubscribe"):
        with connect() as conn:
            conn.execute("UPDATE users SET consent_messages=0, updated_at=? WHERE telegram_id=?",
                         (utc_now(), tg_id))
            conn.commit()
        telegram_api(token, "sendMessage", {
            "chat_id": chat_id,
            "text": "🔕 Уведомления отключены.",
            "reply_markup": subscribe_keyboard(tg_id),
        })
    elif text.startswith("/subscribe"):
        with connect() as conn:
            conn.execute("UPDATE users SET consent_messages=1, updated_at=? WHERE telegram_id=?",
                         (utc_now(), tg_id))
            conn.commit()
        telegram_api(token, "sendMessage", {
            "chat_id": chat_id,
            "text": "🔔 Уведомления включены.",
            "reply_markup": unsubscribe_keyboard(tg_id),
        })


_LAST_UPDATE_ID = 0


def poll_updates_loop() -> None:
    """Фоновый поток: опрос getUpdates, обработка callback_query и команд."""
    global _LAST_UPDATE_ID
    cfg = load_config()
    token = cfg["bot_token"]
    if not token:
        print("[POLL] токен не настроен — опрос отключён", flush=True)
        return
    # убедимся, что webhook снят
    telegram_api(token, "deleteWebhook", {"drop_pending_updates": False})
    print("[POLL] запущен", flush=True)
    while True:
        try:
            ok, result, _, _ = telegram_api(token, "getUpdates", {
                "offset": _LAST_UPDATE_ID + 1,
                "timeout": 25,
                "allowed_updates": ["message", "callback_query"],
            }, timeout=35)
            if ok and isinstance(result, list):
                for upd in result:
                    uid = upd.get("update_id", 0)
                    if uid > _LAST_UPDATE_ID:
                        _LAST_UPDATE_ID = uid
                    try:
                        handle_update(upd)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[POLL] handle_update: {exc}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[POLL] error: {exc}", flush=True)
            time.sleep(5)


def notify_user(telegram_id: int, text: str) -> tuple[bool, str]:
    """Отправить сообщение конкретному пользователю (с проверкой согласия)."""
    cfg = load_config()
    token = cfg["bot_token"]
    with connect() as conn:
        row = conn.execute(
            "SELECT status, consent_messages FROM users WHERE telegram_id=?", (telegram_id,)
        ).fetchone()
    if not row:
        return False, "пользователь не найден"
    if row["status"] != "active":
        return False, f"статус {row['status']}"
    if not row["consent_messages"]:
        return False, "нет согласия на сообщения"
    ok, blocked = send_telegram_message(
        token, telegram_id, text, reply_markup=unsubscribe_keyboard(telegram_id),
    )
    if blocked:
        return False, "заблокирован пользователем"
    return ok, "ok" if ok else "ошибка отправки"


def notify_all(text: str) -> dict:
    """Рассылка всем согласившимся активным пользователям (с ограничением скорости)."""
    cfg = load_config()
    token = cfg["bot_token"]
    with connect() as conn:
        rows = conn.execute(
            "SELECT telegram_id FROM users WHERE status='active' AND consent_messages=1 AND telegram_id IS NOT NULL"
        ).fetchall()
    sent = 0
    blocked = 0
    failed = 0
    for r in rows:
        tg = r["telegram_id"]
        ok, status = notify_user(tg, text)
        if ok:
            sent += 1
        elif status == "заблокирован пользователем":
            blocked += 1
        else:
            failed += 1
        time.sleep(0.05)  # ~20 msg/sec
    return {"total": len(rows), "sent": sent, "blocked": blocked, "failed": failed}


def main() -> None:
    ensure_schema()
    try:
        removed = cleanup_orphan_accounts()
        if removed:
            print(f"[STARTUP] удалено {removed} сиротливых client_accounts", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] startup cleanup: {exc}", flush=True)
    cfg = load_config()
    # фоновый опрос Telegram (callback_query, /start, /stop)
    import threading
    threading.Thread(target=poll_updates_loop, daemon=True).start()
    print(
        f"registration service on http://{HOST}:{PORT} | db={DB_PATH} | "
        f"bot={'@' + cfg['bot_username'] if cfg['bot_username'] else 'НЕ НАСТРОЕН'}",
        flush=True,
    )
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
