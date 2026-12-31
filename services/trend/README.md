# Trend-модуль (services/trend)

Отдельный **read-only** сервис: считает внутридневной тренд и вероятность
разворота по символам из таблицы `bots` и пишет атомарный JSON-снимок.
Ничего не торгует, не пишет в БД, не трогает контейнеры и позиции.

- **Основной ТФ — 4h** (`preliminary=false`): только закрытые 4h-свечи.
- **Ранние признаки — 1h/15m** (`early`, `preliminary=true`): незакрытая 4h
  плюс подтверждение по закрытым 1h/15m. Используется только для отображения;
  авто-режим его не использует.
- **Данные**: только публичные Binance USDⓈ-M Futures (`fapi`/`fstream`), без
  API-ключей. История/БД/бэктест не используются.
- **Вселенная**: `SELECT DISTINCT symbol FROM bots` (SQLite read-only). Новые
  строки в `bots` подхватываются без рестарта (опрос раз в 60 с).

## Файлы

| Файл | Назначение |
|---|---|
| `config.json` | все веса, пороги и параметры сервиса/биржи/авто-режима |
| `config.py` | загрузка и валидация конфига (`weights.trend` должны давать 100) |
| `indicators.py` | EMA/SMA, RSI, ATR, ADX(+DI/−DI), MACD, свинги, структура HH/HL/LH/LL, дивергенции, разворотные свечи, дневной VWAP/CVD (день с 00:00 UTC) |
| `scoring.py` | блоки 1–4, `analyze_symbol`, `collect_symbol_data`, `public_symbol_json` |
| `binance_client.py` | REST-клиент, `WSManager` (combined streams), лимитер, общий `AccountGate`/fallback |
| `universe.py` | пути окружения, чтение вселенной из БД, `UniverseTracker` (diff added/removed) |
| `app.py` | `TrendService`: warmup, фоновые циклы, снимок, JSONL, lock, CLI |
| `tests/test_trend.py` | stdlib unittest-тесты (без сети) |

## Источники данных

REST (`config.json → exchange`):

- `GET /fapi/v1/klines` — `limit=300` на старте для `4h`, `1h`, `15m`;
  ресинк последних 5 свечей после WS-коннекта/реконнекта.
- `GET /futures/data/openInterestHist` — `period=1h` и `4h`, `limit=30`.
- `GET /futures/data/globalLongShortAccountRatio` — `1h`/`4h`, `limit=30`.
- `GET /futures/data/topLongShortAccountRatio` — `1h`/`4h`, `limit=30`.
- `GET /futures/data/takerlongshortRatio` — `1h`/`4h`, `limit=30`.
- `GET /fapi/v1/premiumIndex` — ставка фандинга и mark price (общий срез
  раз в 60 с + точечно при прогреве).
- `GET /fapi/v1/fundingRate?limit=30` — история фандинга для экстремумов и
  смены знака.

WS: combined streams `<symbol>@kline_4h|1h|15m` на `wss://fstream.binance.com/ws`,
чанки подписки по 100, авто-реконнект с backoff 1–30 с. На закрытой свече —
пересчёт; при подключении/реконнекте — REST-ресинк.

Обновление метрик в фоне разнесено по времени (jitter по `crc32(symbol)`):
`1h` — ~15 мин, `4h` — ~1 ч, фандинг — ~1 ч. Пересчёт основного блока —
каждые 15 мин и по событиям закрытия свечей.

Дневные VWAP и CVD считаются от 00:00 UTC; дельта/CVD — по taker buy volume
(`takerBuyBaseVolume`).

## Вселенная и отказоустойчивость

- БД открывается как `file:<path>?mode=ro`, только `SELECT DISTINCT symbol FROM bots`.
- `universe_refresh_sec=60`: новый символ добавляется (ставится на прогрев),
  исчезнувший — удаляется из расчёта; снимок пересчитывается.
- Ошибка чтения БД / пустая вселенная / временная недоступность Binance **не
  завершают** long-running сервис: причина попадает в `universe_error` /
  `errors` / `global_errors` / `status`, сервис продолжает работать.
- `lock` (`data/trend_<env>.lock`) не даёт запустить два экземпляра на одно
  окружение; при остановке пишется снимок `status="stopped"`.
- Свежий статус снимка: `warming_up` → `ok` (или `error`, `stopped`).

## Снимок `data/trend_<env>.json`

Пишется атомарно (tmp + `os.replace`), схема `schema_version=1`:

```json
{
  "schema_version": 1,
  "env": "live",
  "status": "ok",
  "updated_at": "2026-12-21T21:11:37.053000Z",
  "updated_at_ms": 1797887497053,
  "started_at": "2026-12-21T21:10:10.012000Z",
  "preliminary_mode": "A",
  "timeframes": {"main": "4h", "early": ["1h", "15m"], "recompute": "15m"},
  "universe": ["BTCUSDT", "..."],
  "universe_source": "/app/data/bot_live.db",
  "universe_error": null,
  "warming_symbols": [],
  "errors": {},
  "global_errors": {},
  "auto_mode": {"start_score": 50, "...": "..."},
  "config": {"auto_mode": {"...": "..."}, "snapshot_max_age_sec": 1800, "min_bars": {}, "thresholds": {}},
  "symbols": {
    "BTCUSDT": {
      "symbol": "BTCUSDT",
      "time": "2026-12-21T21:11:36.750000Z",
      "trend": "STRONG_UP",
      "trend_score": 62,
      "trend_strength": 71.5,
      "reversal_probability": 18,
      "reversal_direction": "DOWN",
      "preliminary": false,
      "signals": ["EMA bull stack", "..."],
      "recommendation": "TREND_LONG",
      "meta": {
        "price": 44792.1,
        "atr_pct": 2.03,
        "adx": 14.01,
        "plus_di": 14.72,
        "minus_di": 20.36,
        "ema20": 0, "ema50": 0, "ema200": 0,
        "ema50_slope_pct": -0.32,
        "structure": "mixed",
        "vwap": 45303.3,
        "vwap_diff_pct": -1.13,
        "cvd": -4182.34,
        "cvd_ratio_1h": -0.0735,
        "price_change_pct_1h": -1.2,
        "oi_change_pct_1h": -0.04,
        "oi_change_pct_4h": 3.57,
        "taker_ratio_1h": 0.87,
        "volume_ratio_4h": 0.95,
        "funding_rate": 0.0000613
      },
      "early": {
        "symbol": "BTCUSDT",
        "time": "2026-12-21T21:11:36.750000Z",
        "trend": "STRONG_UP",
        "trend_score": 58,
        "trend_strength": 66.1,
        "reversal_probability": 25,
        "reversal_direction": "DOWN",
        "preliminary": true,
        "signals": ["..."],
        "recommendation": "TREND_LONG"
      }
    }
  },
  "stats": {
    "symbols_universe": 66, "symbols_ready": 66, "symbols_errors": 0,
    "compute_count": 1, "last_compute_ms": 0, "last_compute_duration_ms": 11,
    "service_weight_1m": 400, "shared_weight_1m": 0,
    "requests": {}, "ws": {}, "gate_file": "/app/bot/data/binance_gate_live.json"
  }
}
```

`early` отсутствует/`null`, если незакрытой 4h-свечи ещё нет. `errors` —
словарь `symbol → {источник: ошибка}` (например, временный отказ
`/futures/data/*`); расчёт при этом продолжается по остальным данным.
`warming_symbols` — символы вселенной, для которых ещё нет готового расчёта.

## Тренд, сила, разворот, рекомендация

`trend_score` — целое −100…100; сумма взвешенных компонентов
(`config.json → weights.trend`, сумма 100):

| компонент | вес | смысл |
|---|---:|---|
| `ema_stack` | 20 | цена/EMA20/EMA50/EMA200 (4h) |
| `ema_slope` | 10 | наклон EMA50 за `ema_slope_bars` |
| `structure` | 15 | HH/HL или LH/LL по свингам 4h |
| `vwap` | 10 | отклонение цены от дневного VWAP (00:00 UTC) |
| `adx` | 25 | ADX(14) + направление DI на 4h |
| `oi` | 8 | изменение OI 1h/4h + согласованность с ценой |
| `cvd` | 7 | дневной CVD (taker buy volume) |
| `volume` | 5 | объём относительно MA20 |

`trend`: `STRONG_UP` / `WEAK_UP` / `STRONG_DOWN` / `WEAK_DOWN` / `FLAT`.
`FLAT` — при `ADX < adx_flat` (20) или `ATR% < atr_noise_min_pct` (0.08),
а также при слабом score; `STRONG_*` требует `|score| >= 50` и `ADX >= 25`.
`trend_strength` 0…100: нормированные ADX (0.8) и перевес DI (0.2), при
шумном ATR (<0.08%) множится на 0.5.

`reversal_probability` 0…100 и `reversal_direction` (`UP`/`DOWN`/`NONE`) —
сумма независимых признаков разворота с весами `weights.reversal`:
RSI/MACD-дивергенции 1h, разворот ADX вниз с >40, пробой свинга 1h против
тренда, перекос толпы (global vs top long/short), экстремум/смена знака
фандинга, OI-спайк на экстремуме/падение OI (ликвидации), разворотная
свеча 1h/15m с объёмом, перегрев ADX >50. Итог ограничен 100.

`recommendation`:
- `WATCH_REVERSAL` — `reversal_probability >= 60`;
- иначе `TREND_LONG` при `WEAK_UP`/`STRONG_UP`, `TREND_SHORT` при
  `WEAK_DOWN`/`STRONG_DOWN`;
- иначе `NO_TRADE`.

`signals` — человекочитаемые причины (EMA stack/slope, структура, VWAP, ADX,
DI, OI, CVD, taker ratio, объём, признаки разворота).

## Лог решений `logs/trend_decisions_<env>.jsonl`

На каждый пересчёт и каждый готовый символ пишется строка:

```json
{
  "time": "2026-12-21T21:11:37.053000Z",
  "symbol": "BTCUSDT",
  "decision": {"symbol": "BTCUSDT", "...": "public JSON как в снимке"},
  "reasons": {"trend_breakdown": {"weights": {}, "scores": {}, "points": {}, "trend": "..."}, "reversal": {}},
  "early_reasons": null,
  "errors": null
}
```

Ротация при достижении 50 МБ: текущий файл переименовывается в `.1`.
Ошибки/причины расчёта также идут в stdout-журнал сервиса.

## Авто-режим (потребляет API)

Пороги лежат в `config.json → auto_mode` и дублируются в снимок
(`auto_mode` и `config.auto_mode`), чтобы API читал актуальные значения без
рестарта. Правила (реализация — `artifacts/api-server/src/lib/trendDecision.ts`,
`autoMode.ts`):

- **старт** (только `preliminary=false`): `recommendation` в
  `allowed_recommendations` (`TREND_LONG`/`TREND_SHORT`), `trend` в
  `allowed_trends` (`STRONG_UP`/`STRONG_DOWN`), направления согласованы,
  `|trend_score| >= 50`, `trend_strength >= 40`, `reversal_probability < 60`;
- **мягкий стоп** (`stop_source="auto_trend"`, позиция доводится до флэта):
  `trend=FLAT` или `recommendation=NO_TRADE/WATCH_REVERSAL`, или
  `|trend_score| < 20`, или `reversal_probability >= 60`;
- при отсутствии/устаревании снимка (`updated_at` старше
  `snapshot_max_age_sec`), `status != "ok"` или чужом `env` новые старты и
  стопы не выполняются; восстановление ботов с открытыми позициями
  сохраняется; ручная остановка (`stop_source="manual"`) приоритетна;
- лимит стартов/тик и пауза задаются в API (`AUTO_MODE_MAX_STARTS_PER_TICK`,
  `AUTO_MODE_START_DELAY_MS`, по умолчанию 3 и 10 с).

`early`/`preliminary=true` в авто-решениях не участвуют.

## Лимиты Binance и общий gate

- Собственный лимитер: `exchange.max_weight_per_min=600` (скользящее окно 60 с).
- Жёсткий порог общего веса: `exchange.hard_weight_limit=1500`.
- Concurrency 4, stagger 0.05 с между запросами, таймаут 15 с, до 3 повторов
  с backoff 2 с.
- Общий с ботами `AccountGate` (`bot/binance_gate.py`, файлы
  `bot/data/binance_gate_<env>.json.*`): при импорте `binance`/py-binance
  используется он; без них — локальный `_FallbackGate` того же формата.
- `-1003/429/418`: запись бана в общий gate, ожидание без долбёжки
  (`ban_wait_max_sec=300`, при слишком долгом бане — исключение).
- `-4400`: локальный exponential backoff без глобального бана.
- `/futures/data/*` может не отдавать `X-MBX-USED-WEIGHT-1M` — общий вес в
  production поддерживают файлы ботов; сервис учитывает и свой лимитер.

## Запуск

Отдельный compose-файл (не входит в основной `docker-compose.yml`, не
затрагивает `api-*`/`dashboard-*`; контейнер использует образ
`replit_scalper-api`):

```bash
# Только после согласования:
sudo docker compose -f docker-compose.trend.yml up -d trend-live
sudo docker compose -f docker-compose.trend.yml logs -f trend-live
sudo docker compose -f docker-compose.trend.yml down
```

Сервисы: `trend-live` (`/app/data/trend_live.json`) и `trend-testnet`
(`/app/data/trend_testnet.json`). Healthcheck проверяет свежесть снимка,
`status=="ok"` и совпадение `env`.

Разовый расчёт без WS (для отладки; чтобы не занять рабочий lock/снимок,
переопределите пути через env):

```bash
sudo docker run --rm \
  -v "$PWD/services/trend:/app/services/trend:ro" \
  -v "$PWD/bot/binance_gate.py:/app/bot/binance_gate.py:ro" \
  -v "$PWD/bot/data:/app/bot/data" \
  -v /tmp/trend_smoke:/tmp/out \
  -e TREND_ENV=live -e BOT_ENV=live -e BINANCE_TESTNET=false \
  -e TREND_DB_PATH=/app/data/bot_live.db \
  -e TREND_SNAPSHOT_PATH=/tmp/out/trend_live.json \
  -e TREND_DECISIONS_LOG=/tmp/out/decisions_live.jsonl \
  -e TREND_LOCK_PATH=/tmp/out/trend_live.lock \
  -e TREND_GATE_PATH=/tmp/out/binance_gate_live.json \
  -e TREND_LOG_DIR=/tmp/out \
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONUNBUFFERED=1 \
  --entrypoint python3 replit_scalper-api -m services.trend.app \
  --once --symbols BTCUSDT,ETHUSDT
```

`--once` — REST-прогрев и один расчёт без WS; `--symbols` — только
отладочный smoke, переопределяет вселенную (не читает `bots`). Без `--once`
сервис работает постоянно (WS + фоновые циклы) и корректно завершается по
SIGINT/SIGTERM, записывая `status="stopped"`.

### Переменные окружения

| Переменная | Значение по умолчанию | Назначение |
|---|---|---|
| `TREND_ENV` / `BOT_ENV` | `live` | окружение (`live`/`testnet`) |
| `TREND_CONFIG` | `services/trend/config.json` | путь к конфигу |
| `TREND_DB_PATH` | `data/bot_live.db` (live) / `data/bot.db` | SQLite вселенной |
| `TREND_DATA_DIR` | `data/` | каталог снимка/lock по умолчанию |
| `TREND_LOG_DIR` | `logs/` | каталог JSONL по умолчанию |
| `TREND_SNAPSHOT_PATH` | `data/trend_<env>.json` | явный путь снимка |
| `TREND_DECISIONS_LOG` | `logs/trend_decisions_<env>.jsonl` | явный путь JSONL |
| `TREND_LOCK_PATH` | `data/trend_<env>.lock` | lock-файл |
| `TREND_GATE_PATH` | `bot/data/binance_gate_<env>.json` | общий gate |
| `TREND_LOG_LEVEL` | `INFO` | уровень логов |
| `BINANCE_TESTNET` | `false`/`true` по env | testnet/mainnet для gate |
| `BINANCE_GATE_ENABLED` | `1` | включить общий gate |
| `BINANCE_WEIGHT_LIMIT_1M` | `2400` | лимит веса Binance |
| `BINANCE_SHED_AT` | `0.35` live / `0.5` testnet | порог shedding в gate |
| `BINANCE_WEIGHT_SOURCE` | `header` live / `local` testnet | источник веса |

## API и дашборд

- `GET /api/trend` (`artifacts/api-server/src/routes/trend.ts`) отдаёт снимок
  плюс вычисленные `available`, `usable`, `stale`, `age_sec`,
  `max_age_sec`, `unavailable_reason`, `auto_mode`.
- Дашборд: вкладка **«Тренд»** (`artifacts/dashboard/src/TrendTab.tsx`) —
  только отображение: статус/свежесть/ошибки/warming, сводка, фильтры и
  сортировки, preview авто-старт/стоп, таблица с `signals`, `meta`, `early`.
  Ничего не запускает и не останавливает.

## Тесты

```bash
# Ядро (stdlib unittest, без сети):
python3 -m unittest services.trend.tests.test_trend -v

# API-правила (в контейнере с Node 20):
sudo docker run --rm \
  -v "$PWD/artifacts/api-server/src:/app/artifacts/api-server/src:ro" \
  -v "$PWD/artifacts/api-server/test:/app/artifacts/api-server/test:ro" \
  --entrypoint /app/artifacts/api-server/node_modules/.bin/tsx \
  replit_scalper-api --test /app/artifacts/api-server/test/trendDecision.test.ts
```

## Эксплуатационные заметки

- Сервис не требует API-ключей и не делает приватных запросов.
- Данные в снимке — только текущие с биржи; история копится в памяти
  процесса (до `max_klines_keep=320` свечей на ТФ) и после рестарта
  перечитывается с Binance (300 свечей на старте).
- Если снимок отсутствует/устарел/`status != "ok"` — API и авто-режим
  безопасно деградируют (дашборд показывает предупреждение, старты/стопы
  пропускаются, восстановление открытых позиций сохраняется).
- Все веса и пороги меняются в `config.json`; для применения нужен рестарт
  trend-контейнера. Пороги `auto_mode` подхватываются API из свежего снимка
  без рестарта API.
