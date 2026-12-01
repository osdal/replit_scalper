# ops: read-only страница «Контроль»

Отдельный сервис для вкладки **Контроль** в live-дашборде. Нужен, чтобы не
читать логи руками и при этом **не трогать api-server**: live-контейнер
запускает `tsx src/index.ts` без watch, поэтому новый маршрут в api-server
потребовал бы рестарта `replit_scalper-api-live`.

Сервис ничего не пишет и не ходит в Binance: только читает файлы состояния и
SQLite в режиме `mode=ro`.

## Что читает

| Источник | Панель |
| --- | --- |
| `bot/data/binance_gate_live.json.*` | Здоровье: вес, баны, свежесть |
| `bot/state_live_*.json`, `data/chain_debt_live.csv`, `data/chain_debt_income_live.json`, `data/bot_live.db` | Цепочки: глубина, нотионал, долг, топ-10 худших |
| `data/quant_status_live.csv` | Здоровье: активные Quantitative Rules locks |
| `data/daily_exchange_pnl.csv` | Деньги: net по дням |
| `data/binance_ban_events_live.log`, `bot/logs/events.log` | Лента событий |
| `data/bot_live.db` (`bots`) | Здоровье: heartbeat, открытые позиции |

Долг по символам считается из income-кэша той же функцией, что и
`bot/chain_debt_snapshot.py --with-income`: сеть не используется.

## Запуск

```bash
python3 -m ops.ops_server                     # 127.0.0.1:5013
OPS_PORT=5013 OPS_ROOT=/opt/trading-bot python3 -m ops.ops_server
```

Проверка без запуска сервера:

```bash
python3 -m ops.ops_snapshot --root /opt/trading-bot --pretty
python3 -m unittest discover -s tests -p 'test_ops_snapshot.py' -v
```

## Endpoints

- `GET /ops/summary` — снапшот (кеш `OPS_CACHE_TTL_SEC`, по умолчанию 10 с);
- `GET /ops/healthz` — `{"ok": true}`;
- остальные методы → 405, другие пути → 404.

## Дашборд

`artifacts/dashboard` проксирует `/ops-api/*` → `/ops/*` (см. `vite.config.ts`).
Адрес сервиса задаётся `DASHBOARD_OPS_TARGET`; по умолчанию live-режим ждёт
`http://api-live:5013`, остальные — `http://127.0.0.1:5013`.

## Постоянный запуск (docker compose)

Здесь принят docker compose, а не systemd: `dashboard-live` работает в
контейнере и не видит host loopback (`127.0.0.1` внутри контейнера — это сам
контейнер, `host.docker.internal` не резолвится). Поэтому сервис поднимается
в compose-сети под alias `ops`, а на хост публикуется только
`127.0.0.1:5013`:

```bash
docker compose -f docker-compose.yml -f docker-compose.ops.yml up -d ops
docker compose -f docker-compose.yml -f docker-compose.ops.yml logs -f ops
```

Проверка:

```bash
curl -s http://127.0.0.1:5013/ops/healthz
curl -s http://127.0.0.1:5013/ops/summary | head
```

`restart: unless-stopped` даёт автозапуск после ребута и рестарт при падении;
healthcheck дергает `/ops/healthz` каждые 30 с. Обновление кода — после
`git pull` достаточно `up -d ops` (контейнер пересоздастся).

После изменения `vite.config.ts`/env пересоздаётся только dashboard, без
api-live и ботов:

```bash
docker compose -f docker-compose.yml -f docker-compose.ops.yml \
  up -d --no-deps --force-recreate dashboard-live
```

## Пороги

Пороги вынесены в константы `ops/ops_snapshot.py` и частично переопределяются
env:

- вес Binance: warn 50%, crit 75% от `BINANCE_WEIGHT_LIMIT_1M` (2400);
- gate-файл считается протухшим через 60 с;
- heartbeat: warn 120 с, crit 300 с;
- глубина цепочки: warn 5, crit 6;
- долг одной цепочки — в % от кошелька: warn ≤ −3%, crit ≤ −6%
  (`OPS_CHAIN_DEBT_WARN_PCT` / `OPS_CHAIN_DEBT_CRIT_PCT`); если кошелёк
  неизвестен/нулевой, используется фолбэк −$1 / −$2;
- суммарный долг всех цепочек — в % от кошелька: warn ≤ −40%, crit ≤ −60%
  (`OPS_TOTAL_DEBT_WARN_PCT` / `OPS_TOTAL_DEBT_CRIT_PCT`); показывается
  отдельной карточкой и предупреждением;
- дневной net: warn ≤ −$3, crit ≤ −$5.
