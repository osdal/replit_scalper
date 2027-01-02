#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборка единого архива локальной версии:
  downloads/ai-chart-terminal.zip — без активной лицензии работает как FREE
  (1 пара, ручной ИИ), после кода активации из /pro — полный PRO (66 пар,
  автоматический ИИ). Внутри встроен публичный ключ Ed25519.

Исходник: /opt/trading-bot/trading-bot-installer (рабочее дерево, включая
незакоммиченные изменения). Секреты, .env*, БД, логи, data, .git и node_modules
в архив не попадают.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SRC = Path("/opt/trading-bot/trading-bot-installer")
BILLING_DIR = Path("/opt/trading-bot/pro-billing")
OUT_DIR = BILLING_DIR / "downloads"
ROOT_NAME = "ai-chart-terminal"

LICENSE_API_URL = os.environ.get("PRO_BILLING_LOCAL_URL", "http://127.0.0.1:5110")
PRIVATE_KEY_PATH = Path(
    os.environ.get("PRO_BILLING_LICENSE_PRIVATE_KEY")
    or "/opt/trading-bot/pro-billing/data/license_ed25519_private.pem"
)

EXCLUDED_DIR_NAMES = {
    ".git",
    ".pytest_cache",
    ".vscode",
    ".idea",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
}
EXCLUDED_PREFIXES = (
    "data/",
    "logs/",
    "bot/logs/",
    "bot/data/",
    "bot/configs/disabled/",
)
ALLOWED_DOTENV = {".env.example", ".env.live.example", ".env.testnet.example"}
EXCLUDED_SUFFIXES = (
    ".log",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".pyc",
    ".pyo",
    ".pem",
    ".key",
    ".tsbuildinfo",
)
EXCLUDED_NAMES = {
    ".DS_Store",
    "Thumbs.db",
    "registration_config.json",
}


def derive_public_key_from_private() -> str:
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(PRIVATE_KEY_PATH.read_bytes(), password=None)
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def get_public_key_pem() -> tuple[str, str]:
    """Публичный ключ продакшен-сервиса лицензий (PEM, key_id)."""
    try:
        with urllib.request.urlopen(f"{LICENSE_API_URL}/license/public-key", timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        pem = str(data.get("public_key_pem") or "").strip()
        key_id = str(data.get("key_id") or "")
        if pem.startswith("-----BEGIN PUBLIC KEY-----"):
            full_pem = pem + "\n"
            derived_id = hashlib.sha256(full_pem.encode("utf-8")).hexdigest()[:16]
            if key_id and key_id != derived_id:
                raise RuntimeError(f"key_id mismatch: api={key_id} pem={derived_id}")
            return full_pem, derived_id
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] local license API unavailable ({exc}); deriving from private key")
    pem = derive_public_key_from_private().strip()
    return pem + "\n", hashlib.sha256((pem + "\n").encode("utf-8")).hexdigest()[:16]


def edition_ts(public_key_pem: str) -> str:
    # Единая локальная редакция: без активной лицензии — FREE, после кода
    # активации из /pro — полный PRO. SITE_ADMIN_MODE всегда false: ручной
    # переключатель Free/PRO на /settings доступен только на владельческом сайте.
    return (
        "// Единая локальная редакция: без лицензии — FREE (1 пара, ручной ИИ).\n"
        "// После активации кода из /pro включается полный PRO-режим.\n"
        "// Публичный ключ Ed25519 сервиса лицензий ai-chart.duckdns.org.\n"
        "// Приватный ключ на локальной машине не хранится.\n"
        'export const APP_EDITION: "free" | "pro" = "pro";\n'
        f"export const LICENSE_PUBLIC_KEY_PEM = `{public_key_pem}`;\n"
        "export const SITE_ADMIN_MODE = false;\n"
    )


LOCAL_README = """# AI Chart Terminal — локальная версия (FREE / PRO)

Единый архив: без активной лицензии приложение работает в FREE-режиме (1 пара,
ручной ИИ), после ввода кода активации из `/pro` включается полный PRO (все 66
пар, автоматический ИИ). Binance-ключи, боты и база данных остаются локально;
сайт `ai-chart.duckdns.org/pro` принимает оплату, ведёт аккаунт и выдаёт лицензию.

## Установка

```bash
chmod +x install.sh
./install.sh
```

На Windows запустите `install.bat` (нужны Git for Windows, Python и Docker Desktop).

## Активация лицензии

1. Откройте https://ai-chart.duckdns.org/pro/ и войдите через Telegram.
2. Оплатите доступ USDT BEP20 (1 USDT = 1 сутки, минимум 1 USDT).
3. В кабинете нажмите «Получить код активации» и скопируйте одноразовый код
   вида `PRO-XXXX-XXXX-XXXX`.
4. Откройте локальный дашборд http://localhost:5276, в панели «Лицензия»
   вставьте код и нажмите «Активировать».

Активная лицензия разрешает все 66 пар одновременно, включает автоматический
AI-разбор графика и авторежим для LIVE (Auto LIVE). В TESTNET авторежим
доступен всегда (демо PRO). Периодически
(и по кнопке «Проверить») версия сверяет лицензию онлайн и получает актуальный
срок оплаты и сумму оплаченных дней.
При истечении или отвязке лицензии версия возвращается в обычный FREE-режим:
1 активная пара, ручной AI-разбор (скриншот + промпт в свой ИИ), ручные заявки
разрешены; управление открытыми позициями, закрытие, Stop/Kill и TP/SL
продолжают работать.

Лицензия привязана к одной установке на Telegram-аккаунт. Отвязать установку
и активировать другую можно в кабинете `/pro`.

## Ключи и настройки `/settings`

После установки откройте http://localhost:5276 и зарегистрируйте установку
через Telegram (карточка регистрации в дашборде). После привязки доступ к
настройкам бота http://localhost:5276/settings открывается автоматически —
пароль не нужен. На странице задаются ключи Binance. Ключи AI общие для Live
и Testnet (один ключ на установку). Ключи для автоматического AI-разбора
доступны при активном PRO; в TESTNET работает демо PRO без лицензии
(без PRO карточки заблокированы с пометкой «только в PRO»):
- Gemini / Groq / OpenRouter-free — квота 10 успешных использований за каждый
  оплаченный $1 доната (сумма оплаченных дней × 10);
- OpenRouter PRO — без квоты, модель выбирается в окне ручной заявки
  (по умолчанию `google/gemini-2.5-flash`).
Ключи хранятся в `.env.live`, в интерфейсе показывается только маска. В
браузере ключи не вводятся.

Локальная версия не имеет ручного переключателя Free/PRO: PRO включается только
оплаченной лицензией/кодом активации. Ключи Binance применяются к запущенным
ботам после их перезапуска в дашборде.

## Авторежим торговли

На `/settings` в карточке «Авторежим торговли» расположены настройки
выбранного режима: **Auto LIVE** (только при активном PRO; в FREE
переключатель заблокирован) и **Auto TESTNET** (доступен всегда: в TESTNET
работает демо PRO без лицензии). Ручные заявки авторежим не блокирует.

- Сервер сам (без открытого браузера) раз в 15 минут выбирает до 12 уникальных
  пар по рейтингам на 15m (топ-3 по `recommendation_score`, `atr_pct`,
  `|ema_dev_pct|`, `|move_pct|`), рисует PNG-график 1280×720, отправляет его
  выбранному ИИ и создаёт рыночные заявки объёмом из настроек авторежима.
- В настройках панели задаются объём входа (USD), ИИ-провайдер
  (`auto`, `openrouter_paid`, `gemini`, `openrouter`, `groq`) и модель для
  явного провайдера. Режим `auto`: OpenRouter PRO при наличии ключа, иначе
  бесплатные по квоте в порядке Gemini → OpenRouter-free → Groq.
- Исполняются только сигналы `market` в пределах свободных слотов
  (`max_positions` / `max_positions_with_expired`); `limit` и `WAIT` не
  исполняются. Пара с открытой позицией или активной заявкой пропускается.
  SL/TP берутся из ответа ИИ и переводятся в проценты. Бот выбранной пары
  запускается и армируется автоматически.
- При выключении авторежима или окончании/отзыве PRO новые входы не создаются,
  ожидающие auto-заявки отменяются, а открытые позиции и уже взятые заявки
  продолжают сопровождаться. Планировщик сам выключает режим при потере PRO
  (на LIVE); в TESTNET (демо PRO) потери PRO нет.
- Состояние хранится в `data/auto_mode_live.json` и
  `data/auto_mode_testnet.json`; на `/settings` видны ближайший/последний тик,
  результат по каждой паре (направление, заявка, SL/TP, причина пропуска,
  ответ ИИ) и история последних 20 тиков.

## Обновления

Локальная установка периодически (по умолчанию раз в 6 часов, а также при
открытии `/settings` и по кнопке «Проверить обновления») сравнивает свою версию
(`VERSION`) с версией на сайте. Если доступна новая версия, в карточке
«Обновления» на `/settings` появляется значок «Есть обновление» и кнопка
«Обновить до <версии>» — она доступна всем локальным установкам, включая FREE.

Установку выполняет хост-агент `update_agent.py` (запускается установщиком и
`start.sh`/`start.bat`; на Windows при установке добавляется в автозапуск при
входе в систему и работает скрыто, поэтому обновление доступно без запуска
ярлыка; вручную — `python3 update_agent.py` в папке установки). Он скачивает архив, проверяет SHA-256, сохраняет `.env*`, `data/`,
`logs/`, `bot/configs` и пользовательские настройки, пересобирает и
перезапускает docker-стек. Запущенные боты на время обновления
останавливаются и автоматически возвращаются после запуска стека; открытые
позиции сохраняются. На время обновления дашборд может быть недоступен
1–3 минуты.
"""


def rel_excluded(rel: Path) -> bool:
    parts = rel.parts
    if any(p in EXCLUDED_DIR_NAMES for p in parts):
        return True
    rel_posix = rel.as_posix()
    if any(rel_posix.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
        return True
    return False


def file_excluded(rel: Path) -> bool:
    name = rel.name
    if name in EXCLUDED_NAMES:
        return True
    if name == ".env" or (name.startswith(".env.") and name not in ALLOWED_DOTENV):
        return True
    if name.startswith("state_") and name.endswith(".json"):
        return True
    if name.startswith("bot.lock"):
        return True
    if name.endswith(EXCLUDED_SUFFIXES):
        return True
    if ".db-" in name:
        return True
    return False


def stage_tree(dest: Path) -> None:
    for root, dirs, files in os.walk(SRC):
        root_path = Path(root)
        rel_root = root_path.relative_to(SRC)
        dirs[:] = sorted(
            d for d in dirs if not rel_excluded(rel_root / d)
        )
        for fname in sorted(files):
            rel = rel_root / fname
            if rel_excluded(rel) or file_excluded(rel):
                continue
            src_file = SRC / rel
            dst_file = dest / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)


def build_zip(stage: Path, out_path: Path) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".zip.tmp")
    files = sorted(p for p in stage.rglob("*") if p.is_file())
    with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in files:
            arc = f"{ROOT_NAME}/{p.relative_to(stage).as_posix()}"
            zi = zipfile.ZipInfo(arc, date_time=time.localtime(p.stat().st_mtime)[:6])
            zi.create_system = 3  # Unix, чтобы сохранить права на install.sh
            zi.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o100755 if p.suffix == ".sh" else 0o100644
            zi.external_attr = mode << 16
            zf.writestr(zi, p.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    os.replace(tmp_out, out_path)
    os.chmod(out_path, 0o644)
    raw = out_path.read_bytes()
    return {
        "path": str(out_path),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "files": len(files),
    }


def validate_zip(path: Path) -> None:
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        if not names:
            raise RuntimeError(f"{path}: empty archive")
        for name in names:
            if not name.startswith(f"{ROOT_NAME}/"):
                raise RuntimeError(f"{path}: unexpected root entry {name}")
            inner = name[len(ROOT_NAME) + 1:]
            p = Path(inner)
            if p.name == ".env" or (p.name.startswith(".env.") and p.name not in ALLOWED_DOTENV):
                raise RuntimeError(f"{path}: secret env leaked: {name}")
            if any(part in {".git", "node_modules", "__pycache__"} for part in p.parts):
                raise RuntimeError(f"{path}: forbidden dir leaked: {name}")
            if p.parts and p.parts[0] in {"data", "logs"}:
                raise RuntimeError(f"{path}: runtime dir leaked: {name}")
            if p.parts[:2] == ("bot", "logs") or p.parts[:2] == ("bot", "data"):
                raise RuntimeError(f"{path}: bot runtime leaked: {name}")
            if p.name.endswith((".pem", ".key", ".db", ".log", ".sqlite", ".sqlite3")):
                raise RuntimeError(f"{path}: sensitive file leaked: {name}")
            if p.name.startswith("state_") and p.name.endswith(".json"):
                raise RuntimeError(f"{path}: state leaked: {name}")
            if "pro-billing" in p.parts or "license_ed25519_private" in name:
                raise RuntimeError(f"{path}: billing leaked: {name}")
        ed_name = f"{ROOT_NAME}/artifacts/api-server/src/edition.ts"
        ed = zf.read(ed_name).decode("utf-8")
        if "SITE_ADMIN_MODE = false" not in ed or "SITE_ADMIN_MODE = true" in ed:
            raise RuntimeError(f"{path}: SITE_ADMIN_MODE must be false in client edition.ts")
        if "BEGIN PUBLIC KEY" not in ed or 'APP_EDITION: "free" | "pro" = "pro"' not in ed:
            raise RuntimeError(f"{path}: edition.ts invalid")
        version_name = f"{ROOT_NAME}/VERSION"
        if version_name not in names or not zf.read(version_name).decode("utf-8").strip():
            raise RuntimeError(f"{path}: VERSION missing or empty")
        required = [
            f"{ROOT_NAME}/VERSION",
            f"{ROOT_NAME}/install.sh",
            f"{ROOT_NAME}/install.bat",
            f"{ROOT_NAME}/start.bat",
            f"{ROOT_NAME}/start.sh",
            f"{ROOT_NAME}/update_agent.py",
            f"{ROOT_NAME}/docker-compose.yml",
            f"{ROOT_NAME}/Dockerfile",
            f"{ROOT_NAME}/.env.live.example",
            f"{ROOT_NAME}/.env.testnet.example",
            f"{ROOT_NAME}/artifacts/dashboard/.env.example",
            f"{ROOT_NAME}/artifacts/dashboard/.env.live.example",
            f"{ROOT_NAME}/artifacts/dashboard/.env.testnet.example",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/license.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/aiQuota.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/manualAi.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/routes/manual-orders.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/settingsAuth.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/settingsStore.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/siteMode.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/version.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/lib/updates.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/routes/license.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/routes/updates.ts",
            f"{ROOT_NAME}/artifacts/api-server/src/routes/settings.ts",
            f"{ROOT_NAME}/artifacts/dashboard/src/LicensePanel.tsx",
            f"{ROOT_NAME}/artifacts/dashboard/src/UpdatesPanel.tsx",
            f"{ROOT_NAME}/artifacts/dashboard/src/SettingsPage.tsx",
        ]
        missing = [r for r in required if r not in names]
        if missing:
            raise RuntimeError(f"{path}: missing required files: {missing}")
        yaml_count = sum(
            1 for n in names
            if n.startswith(f"{ROOT_NAME}/bot/configs/live/config_") and n.endswith(".yaml")
        )
        yaml_count += sum(
            1 for n in names
            if n.startswith(f"{ROOT_NAME}/bot/configs/testnet/config_") and n.endswith(".yaml")
        )
        if yaml_count < 132:
            raise RuntimeError(f"{path}: expected 66+66 pair configs, got {yaml_count}")


def generate_version() -> str:
    """Версия сборки: календарная метка UTC, лексикографически и численно растёт."""
    explicit = (os.environ.get("ARCHIVE_VERSION") or "").strip()
    if explicit:
        if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]{0,63}", explicit):
            raise RuntimeError(f"invalid ARCHIVE_VERSION: {explicit!r}")
        return explicit
    return datetime.now(timezone.utc).strftime("%Y.%m.%d.%H%M%S")


def main() -> int:
    if not SRC.is_dir():
        print(f"source not found: {SRC}", file=sys.stderr)
        return 1
    public_key_pem, key_id = get_public_key_pem()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    version = generate_version()

    with tempfile.TemporaryDirectory(prefix="ai-chart-archives-", dir="/tmp/opencode") as tmp:
        tmp_path = Path(tmp)
        stage = tmp_path / "stage"
        stage.mkdir(parents=True)
        stage_tree(stage)
        (stage / "artifacts" / "api-server" / "src" / "edition.ts").write_text(
            edition_ts(public_key_pem),
            encoding="utf-8",
        )
        (stage / "artifacts" / "api-server" / "src" / "edition.ts").chmod(0o644)
        (stage / "VERSION").write_text(version + "\n", encoding="utf-8")
        (stage / "VERSION").chmod(0o644)
        (stage / "LOCAL_README.md").write_text(LOCAL_README, encoding="utf-8")
        out_path = OUT_DIR / "ai-chart-terminal.zip"
        info = build_zip(stage, out_path)
        validate_zip(out_path)
        print(
            f"[OK] archive: {out_path} version={version} "
            f"({info['files']} files, {info['bytes']} bytes, sha256={info['sha256'][:16]}…)"
        )

    # Удаляем старые раздельные архивы, чтобы остался ровно один файл.
    for legacy_name in ("free.zip", "paid.zip"):
        legacy_path = OUT_DIR / legacy_name
        try:
            legacy_path.unlink()
        except FileNotFoundError:
            pass

    manifest = {
        "version": version,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "license_key_id": key_id,
        "archive": info,
    }
    (OUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(OUT_DIR / "manifest.json", 0o644)
    print(f"license key_id={key_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
