# PRO billing service

Отдельный сервис для сайта `/pro` на `ai-chart.duckdns.org`.

- Telegram-вход (существующий бот регистрации, если токен не задан в env).
- Оплата USDT BEP20: 1 USDT = 1 сутки, уникальная сумма-инвойс (N + 3 знака).
- Автоподтверждение через BSC JSON-RPC: официальный контракт USDT, точная сумма,
  5 подтверждений, уникальный `tx_hash`.
- Админка `/pro/admin`, API с заголовком `X-Admin-Token`.
- Лицензии локальной PRO-версии: подписанный Ed25519-токен, привязка к одной
  установке (`installation_id`) на Telegram-аккаунт, одноразовые коды активации
  `PRO-XXXX-XXXX-XXXX`, периодическая онлайн-проверка `/license/check`.
- Единый архив: `ai-chart-terminal.zip` публично (`/download/ai-chart-terminal.zip`).
  Старые ссылки `/download/free.zip` и `/pro-api/download/paid.zip` продолжают
  работать и отдают тот же файл; PRO включается кодом активации из `/pro`.
- Отдельная SQLite-БД, live-стек и его БД не затрагиваются.

## Файлы

- `app.py` — HTTP-сервер, SQLite, Telegram auth, инвойсы, BSC worker.
- `page-pro.html`, `static/pro.js`, `static/pro.css` — кабинет `/pro`.
- `page-admin.html`, `static/admin.js` — админка `/pro/admin`.
- `.env.example` — шаблон конфигурации.
- `tradingbot-pro-billing.service` — systemd unit.
- `build_archives.py` — сборка и проверка единого `downloads/ai-chart-terminal.zip`
  из рабочего дерева `trading-bot-installer`.
- `downloads/` — единый архив и `manifest.json` (sha256, размер, key_id).

## Запуск

```bash
sudo install -m 644 /opt/trading-bot/pro-billing/tradingbot-pro-billing.service \
  /etc/systemd/system/tradingbot-pro-billing.service
sudo systemctl daemon-reload
sudo systemctl enable --now tradingbot-pro-billing
sudo systemctl status tradingbot-pro-billing
```

Caddy (в блоке `ai-chart.duckdns.org`):

```caddyfile
handle /pro {
    redir * /pro/ 308
}
handle_path /pro-api/* {
    reverse_proxy 127.0.0.1:5110
}
handle_path /pro/* {
    reverse_proxy 127.0.0.1:5110
}
handle_path /download/* {
    reverse_proxy 127.0.0.1:5110
}
```

## Лицензии и архивы

Ключ подписи Ed25519 создаётся автоматически в
`PRO_BILLING_LICENSE_PRIVATE_KEY` (по умолчанию
`data/license_ed25519_private.pem`, права `0600`). Публичный ключ отдаётся
по `GET /license/public-key` и встраивается в единый архив.

Основные маршруты:

- `POST /license/activate` `{code, installation_id, device_name, app_version}` —
  активация установки кодом из `/pro`, возвращает подписанный `token` и `license`.
- `POST /license/check` `{installation_id, token, app_version}` — онлайн-проверка,
  обновляет `last_seen_at` и возвращает актуальный токен с `paid_until`.
- `POST /license/code` (сессия) — одноразовый код активации на TTL
  `PRO_BILLING_ACTIVATION_CODE_TTL_SEC`, только при активной оплате и отсутствии
  привязанной установки.
- `POST /license/unbind` (сессия) — отвязать установку, после чего можно получить
  новый код и активировать другую.
- `GET /download/ai-chart-terminal.zip` — единый публичный архив (старые
  `/download/free.zip` и `/pro-api/download/paid.zip` — совместимые алиасы).
- `GET /updates/latest` — публичные метаданные последней сборки для локальных
  установок: `version`, `built_at`, `sha256`, `bytes`, `download_path`
  (`/download/ai-chart-terminal.zip`) и `archive`. Версия и метаданные берутся
  из `downloads/manifest.json` (его пишет `build_archives.py`).

При активной установке (`status='active'`) новый код не выдаётся до отвязки.
В БД действует уникальный индекс: одна активная установка на пользователя.

## Рекламные баннеры

Центральный сервис хранит баннеры клиентов (файлы в `data/banners/`,
таблицы `banners` и `banner_stats_daily`). Лимит баннеров у пользователя =
сумма оплаченных дней (`paid_days_total`); удаление баннера освобождает слот.
При истечении оплаты баннеры скрываются.

Маршруты (локальный API прокси, токен лицензии передаётся в заголовке
`X-License-Token`):

- `GET /banners/active` — список своих баннеров (требует токен лицензии).
- `POST /banners/impression` `{banner_id}` — +1 показ (суточная статистика).
- `GET /banners/click/<id>` — +1 клик и `302` на ссылку баннера.
- `GET /banners/file/<id>/<filename>` — файл изображения баннера.
- `GET /banners/public` — все активные баннеры пользователей с активной
  оплатой (показываются всем: на сайте и во всех локальных установках),
  без статистики. Управление и статистика — только свои баннеры.
- `POST /banners/public/impression`, `GET /banners/public/click/<id>`,
  `GET /banners/public/file/<id>/<filename>` — то же без токена лицензии,
  но только для баннеров пользователей с активной оплатой.
- `GET /banners` — список своих баннеров (управление, требует токен).
- `POST /banners` — создать баннер `{link, pc: {data, mime}, mobile: {data, mime}}`
  (данные — base64). ПК 1920×200 ≤ 2 МБ, телефон 720×160 ≤ 1 МБ,
  JPG/PNG/WebP.
- `PUT /banners/<id>` — изменить ссылку.
- `DELETE /banners/<id>` — мягкое удаление.

Дни в статистике — по Киеву (`YYYY-MM-DD`).

## Безопасность

- В `PRO_BILLING_WALLET_ADDRESS` указывать только публичный BEP20-адрес.
- `PRO_BILLING_ADMIN_TOKEN` должен быть длинным случайным значением.
- В production `PRO_BILLING_DEV_MODE=0`, `PRO_BILLING_TEST_MODE=0`.
- `PRO_BILLING_COOKIE_SECURE` можно не задавать: при работе за Caddy
  сервис сам выставляет `Secure` по `X-Forwarded-Proto: https`.
- Для Telegram Login Widget домен `ai-chart.duckdns.org` должен быть добавлен
  в BotFather (`/setdomain`) для используемого бота.
