# Trading Bot — документация

Краткое описание: автоматический торговый бот для Binance Futures (USDT-M) и KuCoin Futures, реализующий мультипресетную стратегию (46 пресетов: EMA/SMA кроссы, RSI, MACD, Bollinger, Stochastic, VWAP, ATR, Supertrend, ADX, Ichimoku, свечные паттерны) с HTF-трендом, опциональным LLM-фильтром сигналов (Groq/Gemini/OpenRouter) и скриптом анализа результатов. Поддерживает три режима работы (live, paper, backtest), систему компенсации убытков (recovery), оптимизацию параметров и веб-дашборд.

---

## 1. Архитектура проекта

```
replit_scalper/
├── bot/                          # Основной код бота (Binance Futures)
│   ├── main.py                   # Точка входа, главный цикл, on_candle
│   ├── config.py                 # Config dataclass + YAML load/validation
│   ├── market_data.py            # Загрузка свечей (REST polling каждые 10с)
│   ├── strategy.py               # Signal + индикаторы + 46 пресетов
│   ├── preset_config.py          # Per-preset TP/SL/лимиты (fallback-логика)
│   ├── signal_handler.py         # Подтверждение сигналов (auto/semi-auto)
│   ├── order_manager.py          # Расчёт qty, размещение ордеров, SL/TP, PnL sync
│   ├── position_tracker.py       # Состояние позиции, хиты SL/TP, persistence
│   ├── llm_client.py             # Опциональный LLM-фильтр (Groq/Gemini/OpenRouter)
│   ├── analyze_trades.py         # Скрипт анализа результатов (ANALYTICS.md)
│   ├── recovery_client.py        # HTTP клиент к recovery API (aiohttp)
│   ├── backtester.py             # Движок бэктеста
│   ├── optimizer.py              # Optuna-оптимизация параметров
│   ├── logger.py                 # Двойной логгер (trade-only + events)
│   ├── db_reporter.py            # HTTP репортёр trades/heartbeat в API
│   ├── notifier.py               # Telegram уведомления (PNG-карточки)
│   ├── config_<symbol>.yaml      # Per-symbol конфиги
│   ├── recovery_config.yaml      # Recovery-параметры
│   ├── requirements.txt
│   └── logs/
├── kucoin/                       # KuCoin Futures (отдельный скрипт-тест)
│   ├── main_kucoin.py
│   ├── kucoin_client.py
│   ├── kucoin_config.py
│   └── .env
├── artifacts/
│   ├── api-server/               # Express API (порт 5000)
│   │   └── src/
│   │       ├── routes/           # bots, trades, backtest, recovery, optimizer
│   │       └── init-db.ts        # Инициализация БД из config_*.yaml
│   └── dashboard/                # React/Vite дашборд (порт 5173)
│       └── src/
│           ├── Dashboard.tsx
│           ├── hooks/useApi.ts
│           ├── OptimizerTab.tsx
│           ├── RecoveryTab.tsx
│           └── components/ui/
├── data/
│   └── bot.db                    # SQLite (bots, trades, recovery_chains)
├── config/
│   ├── binance/                  # Binance per-symbol YAML (альтернативная папка)
│   └── kucoin/                   # KuCoin per-symbol YAML
├── support-bot/                  # Telegram support-bot
├── .env.example                  # Пример переменных окружения
├── pyproject.toml                # Python зависимости
├── package.json                  # Node зависимости (dashboard/api)
├── start-all.ps1 / .bat / .sh    # Скрипты запуска
└── README.md
```

### Взаимодействие компонентов

1. `main.py` загружает `config_<symbol>.yaml`, создаёт `AsyncClient` (python-binance).
2. `market_data.start_kline_polling` REST-опрашивает Binance Futures каждые 10 секунд.
3. На закрытой свече вызывается `on_candle` → `strategy.get_signal` (EMA + volume + HTF + ADX).
4. `signal_handler.confirm` — подтверждение сигнала (auto/semi-auto).
5. `recovery_client.claim` — атомарный захват долга через API сервер.
6. `order_manager.open_position` — расчёт qty, MARKET-ордер, SL/TP.
7. `position_tracker` отслеживает hits (SL/TP1/TP2), обновляет состояние, пишет в БД через `db_reporter`.
8. `notifier` отправляет PNG-карточки в Telegram.
9. Dashboard (React) подключается к API серверу (Express) на порту 5000.

---

## 1a. Быстрый старт: открыть дашборд в Oracle Cloud

Основной стек живёт на VM в Oracle Cloud (`92.5.180.72`, регион Frankfurt, Ubuntu
24.04, A1 2 OCPU / 12 GB). Наружу открыт только SSH (22), поэтому браузер
обращается к дашборду через SSH-туннель.

### После перезагрузки компьютера — одна команда

Откройте PowerShell в папке проекта:

```powershell
cd C:\DATA\bots\replit_scalper
ssh oracle-bot
```

Оставьте окно открытым — это туннель. Дальше в браузере:

| Что | Адрес | Стек |
|---|---|---|
| **Live-дашборд** (реальные деньги) | **http://localhost:5176** | Oracle |
| Testnet-дашборд | http://localhost:15173 | Oracle |
| Live API | http://localhost:5001/api | Oracle |
| Testnet API | http://localhost:15000/api | Oracle |

Проброс портов уже настроен в `~/.ssh/config` (алиас `oracle-bot`), отдельно
ничего указывать не нужно.

> Если `ssh oracle-bot` не найден — проверьте, что в `~/.ssh/config` есть блок
> `Host oracle-bot` с `LocalForward 5001/5176/15000/15001/15173/15176`.
> Если изменяли файл — перезапустите туннель (закройте окно и откройте снова).

### Если ничего не открывается

```powershell
ssh oracle-bot "sudo docker compose -f /opt/trading-bot/docker-compose.yml ps"
```

| Симптом | Причина и что делать |
|---|---|
| `Connection refused` на 5176 | На VM не запущены контейнеры: `ssh oracle-bot "cd /opt/trading-bot && sudo docker compose up -d"` |
| Туннель не поднимается | Порт занят на Windows — закройте лишние `ssh -N oracle-bot` (Диспетчер задач) |
| Дашборд есть, ботов нет | Контейнеры поднялись, но боты не запущены (см. ниже) |

### Боты после перезагрузки самой VM

У контейнеров `restart: unless-stopped`, поэтому после ребута VM они поднимаются
сами. **Боты — нет:** в `.env.live` `AUTO_RESTART_BOTS=false` намеренно, чтобы
реальные деньги не поехали торговать без явного действия оператора.

**Правило по умолчанию:** live-ботов не запускаю автоматически при деплое,
рестарте стека, редеплое или любом другом изменении кода. Запускаю только по
явному запросу оператора.

Запустить ботов можно двумя способами:

```bash
# из PowerShell, по SSH
ssh oracle-bot "cd /opt/trading-bot && ./stack.sh"

# или прямо в браузере: Arm, затем Start у нужного бота
```

### Если Oracle остановил инстанс как «простой»

Инстанс считается idle за 7 дней (CPU/сеть/память < 20%) и может быть отключён.
Тогда в консоли OCI нажмите **Start**, затем:

```bash
ssh oracle-bot "cd /opt/trading-bot && ./stack.sh"
```

Защита от этого — keepalive в cron, см. `ORACLE_MIGRATION.md` §8 и
`deploy/oci/keepalive.sh`.

### Что помнить

- **Порт 5001 на Windows должен быть свободен** — он пробрасывается на Oracle.
  Если на Windows поднят локальный live-стек, туннель не стартует, и дашборд
  покажет данные локального стека вместо Oracle.
- **Локальный testnet-стек** (`:5173`) этому не мешает: его порты 5000/5173
  проброшены со сдвигом на 15000/15173.
- Дашборд ходит в API по относительному пути `/api` через vite-прокси, поэтому
  корректен на любом порту и не может случайно показать чужой стек.

Полная инструкция по переезду — в [ORACLE_MIGRATION.md](ORACLE_MIGRATION.md).

---

## 2. Ключевые торговые стратегии

### 2.1 Основной сигнал (EMA Cross + Volume)

Бот использует **EMA-кроссов** на закрытой свече с подтверждением объёмом.

**Условие LONG:**
```
prev.ema_fast <= prev.ema_slow  AND  curr.ema_fast > curr.ema_slow
AND curr.volume >= curr.volume_ma * volume_multiplier
```

**Условие SHORT:**
```
prev.ema_fast >= prev.ema_slow  AND  curr.ema_fast < curr.ema_slow
AND curr.volume >= curr.volume_ma * volume_multiplier
```

Параметры по умолчанию: `ema_fast=12`, `ema_slow=26`, `volume_ma_period=20`, `volume_multiplier=1.5`.

### 2.2 HTF-фильтр (Higher Timeframe)

При `htf_enabled=True` сигналы против тренда старшего ТФ блокируются.
- HTF EMA fast/slow (по умолчанию 12/51 на **1h**)
- Тренд: `LONG` если `htf_ema_fast > htf_ema_slow`, иначе `SHORT`
- Сигнал допускается только если `signal.direction == htf_trend`

### 2.2a Двойной HTF-фильтр

При `htf2_enabled=True` сигнал допускается **только если оба** старших ТФ показывают одинаковый тренд.
- HTF2 EMA fast/slow (по умолчанию 12/26 на **15m**)
- Если HTF1 = LONG, а HTF2 = SHORT → сигнал отклоняется
- Если оба LONG → сигнал допускается
- Если включён только один из фильтров → работает как одиночный

### 2.3 ADX-фильтр

При `adx_threshold > 0` сигналы допускаются только если `curr.adx >= adx_threshold` (по умолчанию 0 = отключён).

### 2.4 Расчёт уровней SL/TP

```
entry = curr["close"]
sl_dist  = entry * sl_pct  / 100
tp1_dist = entry * tp1_pct / 100
tp2_dist = entry * tp2_pct / 100

LONG:  SL = entry - sl_dist,  TP1 = entry + tp1_dist,  TP2 = entry + tp2_dist
SHORT: SL = entry + sl_dist,  TP1 = entry - tp1_dist,  TP2 = entry - tp2_dist
```

### 2.5 Recovery-режим

При `recovery_enabled=True` бот координируется через центральный API сервер:
- Перед входом `recovery.claim()` захватывает свободный долг (chain).
- Qty рассчитывается так, чтобы TP1 покрыл `debt * (1 + bonus_pct/100)`.
- При закрытии `recovery.report(pnl)` обновляет долг; при убытке долг растёт.
- При SL recovery-цепи бот освобождает chain и создаёт новый долг.

### 2.6 Резжимы работы

- **live** — реальная торговля на Binance Futures (USDT-M perpetual).
- **paper** — симуляция без реальных ордеров (используется `paper_balance`).
- **backtest** — прогон на исторических данных через `backtester.py`.

> **Telegram:** уведомления отправляются только для **live** сделок. Paper-сделки не шлют сигналы/события/TP1/TP2/SL в Telegram.

### 2.7 Мультипресетная система

Каждый бот может использовать **несколько пресетов** одновременно. Пресет — это независимая торговая стратегия со своими TP/SL и лимитами.

- Список пресетов задаётся в `enabled_presets` в `config_<symbol>.yaml`.
- Конфигурация пресетов — в `preset_config.py` (`PRESET_CONFIG`), всего **46 пресетов**:
  - `ema_cross_long/short`, `sma_cross_long/short`
  - `rsi_bounce_long/short`, `rsi_divergence_long/short`
  - `macd_momentum_long/short`, `macd_hist_trend_long/short`
  - `bb_bounce_long/short`, `bb_squeeze_breakout_long/short`
  - `stoch_bounce_long/short`, `stoch_obos_long/short`
  - `vwap_return_long/short`, `vwap_band_long/short`
  - `atr_breakout_long/short`, `atr_trailing_long/short`
  - `volume_spike_long/short`, `volume_trend_long/short`
  - `supertrend_long/short`, `supertrend_reentry_long/short`
  - `adx_trend_long/short`, `ichimoku_long/short`, `ichimoku_tk_cross_long/short`
  - `morning_star`, `evening_star`, `engulfing_long/short`
- `get_preset_config(name)` ищет конфиг: точное совпадение → fallback `name+_long/_short` → глобальные дефолты.
- На каждой свече бот выбирает лучший сработавший пресет (по score), применяет его TP/SL.

**Режим пресета (`mode`)** — опциональный ключ в конфиге конкретного пресета:

```python
"macd_hist_trend_long": {"tp": 1.0, "sl": 0.5, "max_per_preset": 0, "mode": "live"},  # торговать этим пресетом live
"stoch_bounce_long":     {"tp": 0.7, "sl": 0.35, "max_per_preset": 0},                  # наследует режим бота (cfg.mode)
```

- `"mode": "paper"` / `"mode": "live"` — переопределяет режим торговли для этого пресета.
- **Приоритет выше, чем у конфига**: если пресет `live`, а бот в `paper` — сделка по этому пресету открывается live. И наоборот.
- Если ключ отсутствует — пресет наследует режим бота из `config_<symbol>.yaml` (`mode: paper|live`).
- Возможно смешивание: например бот в `paper`, но часть пресетов помечена как `live` — такие сделки открываются реальными ордерами, остальные симулируются (бумажные).
- **Внимание**: для live-пресета требуются валидные `BINANCE_API_KEY`/`BINANCE_API_SECRET`; иначе ордер упадёт с ошибкой авторизации (безопасно — реальные сделки не будут открыты).

### 2.8 LLM-фильтр сигналов (опционально)

При `llm_enabled: true` каждый сигнал перед подтверждением отправляется на проверку LLM.

- **Провайдеры** (в порядке приоритета): Groq → Gemini → OpenRouter (с fallback-моделями).
- **Circuit breaker**: после 429/ошибки провайдер блокируется на `llm_backoff_sec` (60с) или `llm_short_backoff_sec` (5с для 429).
- **Rate limiter**: глобальный `llm_calls_per_min` (20/мин).
- **Per-symbol cooldown**: `llm_per_symbol_cooldown_min` (5 мин) — не дёргать LLM по одной паре чаще.
- **Mock-режим**: `llm_mock: true` всегда возвращает `approve`.
- Результат: `True` — сигнал одобрен, `False` — отклонён (записывается как `rejected` с `reject_reason=llm_reject`), `None` — пропуск (провайдеры недоступны/cooldown), сигнал проходит.
- Ошибки LLM не роняют бота — логируются, сигнал пропускается.

---

## 3. Управление рисками

### 3.1 Размер позиции

Бот поддерживает 4 режима расчёта qty (приоритет сверху вниз):

1. `margin_pct > 0` — % от депозита на маржу: `margin = round(balance * pct / 100, 1)`, `qty = margin * leverage / entry`
2. `fixed_notional_usd > 0` — фиксированная маржа в USD: `qty = fixed_notional_usd * leverage / entry`
3. `fixed_qty > 0` — фиксированное количество монет
4. `fixed_risk_usd > 0` — фиксированный риск в USD: `qty = fixed_risk_usd / (entry * sl_pct%)`
5. Иначе — `risk_pct%` от баланса: `risk_amount = balance * risk_pct / 100`, `qty = risk_amount / (entry * sl_pct/100)`

> **Важно:** leverage влияет только на маржу, не на размер позиции в монетах.

### 3.2 Stop-Loss и Take-Profit

- **SL** размещается как `STOP_MARKET` (reduceOnly=True, priceProtect=True).
- **TP1** — `LIMIT` (reduceOnly=True, GTC), закрывает `tp1_close_pct%` позиции (по умолчанию 50%).
- **TP2** — `LIMIT` (reduceOnly=True, GTC), закрывает остаток.
- При срабатывании TP1 SL автоматически переносится в breakeven (`entry_price`).
- **Tick-based SL/TP**: фоновый таск каждые 5 секунд опрашивает тикер и проверяет hits по текущей цене, дополняя свечную проверку.

### 3.2a Пыль (dust), MIN_NOTIONAL и округление quantity

**Округление — только через Decimal.** `_round_step()` (`bot/order_manager.py`) делит
`Decimal(value)` на `Decimal(step)` с `ROUND_FLOOR` вместо `math.floor(value / step) * step`.
Старая float-версия для `qty=73.1, step=0.1` давала `floor(730.9999999999999) * 0.1 = 73.0`,
то есть на один шаг **меньше** позиции: частичное закрытие закрывало 73.0 из 73.1 и оставляло
на бирже остаток 0.1. `_adjust_price()` использует тот же Decimal-путь для цен (`PRICE_FILTER`).

**Пыль — остаток, notional которого ниже биржевого `MIN_NOTIONAL`.** Его нельзя ни защитить,
ни закрыть обычным ордером:

| Попытка закрыть пыль | Ответ Binance |
|---|---|
| `MARKET` + `reduceOnly` | `-2022` «ReduceOnly Order is rejected» |
| обычный `MARKET` | `-4164` «notional must be no smaller than N» |
| `STOP_MARKET closePosition=true` | принимается, но на тестнете для остатка 0.1 биржа записала `quantity=80.8` и при триггере продала 80.8, открыв встречную позицию на ~$81 |

Поэтому `close_dust()` **не выставляет ордера вообще**: пишет WARNING
`[DUST] Residual below minNotional cannot be closed with an order ...` (не чаще раза в 30 минут)
и всегда возвращает `False` — «позиция не закрыта». Остаток безопасен: его notional ниже
`MIN_NOTIONAL` (маржа не расходуется), а в one-way режиме следующий вход неттится с ним и
поглощает его.

`_is_dust_notional(qty, price)` (запас `factor=0.98` на округление цены) работает как guard:

- `open_position` — не ставит TP/SL на пылевую позицию;
- reverse-нога — не открывается, если противоположная нога была бы пылью
  (`last_reverse_skip_reason="dust"`, retry-цикл прерывается);
- `_sync_position_on_start` — пыль на бирже не восстанавливается как позиция, висящие ордера снимаются;
- pre-entry guard — «застрявшая» пыль в трекере не блокирует новый вход.

### 3.3 Recovery-ограничения

- `recovery_max_pct` — макс. % депозита под recovery-сделку.
- `max_positions` — глобальный лимит открытых позиций (через API). Live: `1` (`MAX_POSITIONS=1` в `docker-compose.yml`). Testnet: `10` (`bot/recovery_config.yaml`). Лимит считается по **символам**: слот занимает символ с открытой принятой позицией; reverse-нога в уже открытую позицию слот не занимает и лимитом не блокируется. Слот занимается атомарно резервом непосредственно перед ордером (см. changelog 2026-10-08).
- `loss_streak_trigger` — ❌ **удалён 03.12.2026**: пауза после серии убытков больше не блокирует входы (счётчик остаётся только для отображения в дашборде).
- `daily_loss_limit_usd` — ❌ **удалён из гейта входов 03.12.2026**: блокировки по дневному убытку нет (`DAILY_LOSS_ENABLED=false`, проверка в `/api/trading/check` убрана).
- `max_free_debt_usd` — потолок долга recovery (новые claim запрещены при превышении).

### 3.3a Защита от серии убытков (loss streak)

> ⚠️ **Удалено 03.12.2026.** Пропуск сигналов после серии убытков убран из бота. Единственный лимит убытка — `max_position_loss_pct` (убыток конкретной позиции, сейчас 30%) из дашборда. Ниже — историческое описание.

При последовательных убытках бот **не останавливается**, а отклоняет следующие сигналы с записью причины в БД (`skip:loss_streak_3/5/7`). Это позволяет видеть в аналитике, сколько сигналов было потеряно из-за защиты.

Пороги:
- **3 убытка подряд** — сигнал отклоняется, причина `skip:loss_streak_3`
- **5 убытков подряд** — сигнал отклоняется, причина `skip:loss_streak_5`
- **7 убытков подряд** — сигнал отклоняется, причина `skip:loss_streak_7`

Счётчик сбрасывается при любом TP1/TP2.

**Cooldown**: после достижения порога (3/5/7) счётчик автоматически сбрасывается через 1 час без новых убытков. Это предотвращает бесконечное отклонение сигналов после одной серии убытков.

В `analyze_trades.py` добавлены две версии статистики:
- **Stats WITHOUT rejected trades** — только закрытые сделки (классическая статистика)
- **Stats WITH rejected trades** — закрытые + отклонённые сигналы (считаются как 0 PnL)

Это позволяет оценить, сколько потенциальной прибыли было потеряно из-за защиты.

### 3.4 Синхронизация позиции

При старте бота (`_sync_position_on_start`):
1. Запрашивает позиции с биржи.
2. Если позиция есть, а стейта нет — восстанавливает `Position`, пересчитывает SL/TP из конфига.
3. Если стейт есть, а биржи нет — считает позицию закрытой внешне, чистит состояние.
4. Частичное закрытие / пылевая позиция — авто-детект.

### 3.4a Восстановление из state-файла (stop / restart)

Остановка бота (Stop в дашборде) **не удаляет** state-файл — состояние сохраняется. При старте бот
**предпочитает сохранённый стейт**, если он совпадает с позицией на бирже (направление / entry / qty
в пределах tick/step), и восстанавливает `sl_price`, `tp1_price`, `tp2_price`, `tp1_hit`,
`remaining_qty`, `realized_pnl`, `entry_fill_ms`, `backstop_algo_id`.

- Пересчёт уровней из конфига — **только при расхождении** стейта и позиции.
- Если восстановленный SL уже пробит, бот **не закрывает позицию по рынку принудительно** —
  срабатывает обычный SL / reverse-поток.
- Отсутствующая биржевая защита досоздаётся: TP-limit + `botsl_*` backstop.
- **Объём стейта подгоняется под биржу** (`_adopt_exchange_qty`). Допуск сверки —
  один шаг лота, а шаг бывает крупным: у `UNIUSDT` `stepSize=1`, поэтому `state=5.0`
  и `exchange=4.0` считались совпадением. Такой рассинхрон появляется после ручного
  `reduceOnly` или частичного филла; TP и закрытия потом считаются на несуществующий
  объём (`-2022 reduceOnly rejected`). Теперь при старте state выравнивается по бирже
  (`[SYNC] Qty desync ... adopting exchange qty`), а `total_qty` не уменьшается при
  `tp1_hit=True`.
- **Сбой опроса позиции (-1) не считается флэтом.** `_get_real_position_qty` возвращает
  `-1.0`, если запрос позиций не удался. Раньше это трактовалось как «позиции нет»:
  стейт и backstop снимались, сделка в БД закрывалась. Теперь при `-1` пишется
  `[SYNC] Position poll failed — keeping saved state untouched`, и стейт не трогается.

### 3.5 Защита от дублирования

- Lock-файл `bot.lock.<symbol>` предотвращает запуск двух инстансов одного символа.
- Если при сигнале позиция уже открыта — новый сигнал пропускается.

### 3.6 Reverse-цикл (break-even hedge)

Reverse-цикл — это **безубыточный хедж**: вход по индикаторам, на бирже стоит только TP
(виртуальный SL). При достижении виртуального SL выставляется **обратная рыночная нога** такого
размера, чтобы суммарный PnL на break-even цене был ровно ноль.

**Плановый размер обратной ноги** (E — entry, S — виртуальный SL, Qo — исходный qty, pct — SL в долях):

```
P3_plan   = S * (1 ∓ pct)
held_plan = Qo * |E - S| / |S - P3_plan|
send_qty  = held_plan + Qo
```

(`∓`: `-` для LONG, `+` для SHORT.)

**Точная цель выхода** от фактического reverse-филла `E_rev` (`Qh` — фактический net reverse qty):

```
P* = E_rev ∓ Qo * |E - E_rev| / Qh
```

Так цикл `REVERSE_BE` закрывается в ≈0 минус комиссии.

### 3.6a Метки выхода (`trades.exit_reason`)

- `TP1` / `TP2` — тейк-профиты.
- `SL` — стоп-лосс. Для обычной (не reverse) позиции метка ставится, когда
  биржевой backstop реально исполнился: либо algo-ордер в статусе
  `TRIGGERED`/`FINISHED`, либо у закрывающего филла `clientOrderId`
  начинается с `botsl_` (WLFI 12.12). Раньше такой плановый стоп уходил
  в БД как `stale_close`, потому что его филл не совпадает ни с TP1/TP2,
  ни с ценой биржевого TP. `stale_close` теперь остаётся только для
  действительно необъяснимых закрытий (ручное, чужой ордер, ADL и т.п.).
- `REVERSE_BE` — reverse-цикл закрыт по плановой break-even цели (≈0 минус комиссии), т.е. TP-лимит обратной ноги реально исполнился.
- `REVERSE_BACKSTOP` — reverse-нога закрыта биржевым backstop-ордером; метка ставится **только** если backstop действительно исполнился (непустой `actualOrderId`, статус `TRIGGERED`/`FINISHED`), а не просто отменён.
- `REVERSE_MARKET` — reverse-нога закрыта ботом по рынку/агрессивным marketable-лимитом, вручную или по гэпу (без исполнения планового TP-лимита и без срабатывания backstop).
- `REVERSE_CHAIN_STOP` — цепочка остановлена: либо достигнут лимит глубины (`max_chain_legs`, по умолчанию 4 ноги), либо следующая нога не открылась (retry исчерпан: маржа/биржа/сайзинг); бот принудительно закрыл позицию по рынку (см. 3.6c).
- `REVERSE` — legacy-метка старых reverse-сделок.

### 3.6b Комиссии reverse-цикла (важно)

- Reverse-цикл платит **три ноги**: исходный вход + обратная рыночная нога + закрывающий TP.
  Обратная нога кратна базовому размеру, поэтому оборот ≈ **2.5–3.5×** позиции.
- На Binance USDⓈ-M (taker 0.05% / maker 0.02%) «безубыточный» цикл всё равно стоит
  ≈ **0.04–0.1% от оборота**.

| Нога | Qty | Цена | Тип | Комиссия |
|------|-----|------|-----|----------|
| Вход | 79 | 0.44 | taker | 0.0174 |
| Reverse | 307 | 0.4333 | taker | 0.0665 |
| TP | 228 | 0.4310 | maker | 0.0197 |
| **Итого** | | | | **0.1036** на ~$266 оборота |

### 3.6c Ограниченная reverse-цепочка (2-й разворот)

Если **первый разворот не удался** (рынок «пилит» обратно в сторону исходного направления), бот может
открыть **второй разворот** обратно на исходную сторону. Размер второй ноги считается так, чтобы
**весь** ордербук (плюс уже реализованный PnL цикла, минус комиссии) вышел в ноль на целевой цене.

**Формулы** (`P` — текущая цена, `N` — текущий знаковый нетто-объём; `w` — в долях):

```
w       = reverse_breakeven_pct + reverse_fee_buffer_pct
T       = P * (1 ± w)               # цель: - для LONG, + для SHORT
S_total = -net_realized / (T - P)   # суммарный требуемый размер книги
q       = S_total - N               # объём новой ноги
```

**Ключи конфига** (значения по умолчанию):

| Ключ | По умолчанию | Смысл |
|------|--------------|-------|
| `reverse_sl_pct` | `1.0` | Виртуальный SL reverse-ноги, % |
| `reverse_fee_buffer_pct` | `0.0` | Буфер на комиссии в целевой цене, % |
| `max_chain_legs` | `4` | Максимум ног цепочки, включая исходную (4 = исходная + до 3 разворотов). `1` = без реверсов, `<= 0` = без лимита. Env `MAX_CHAIN_LEGS` перекрывает |

> **Лимит глубины — `max_chain_legs` (с 19.12.2026).** По умолчанию 4 ноги
> (3 реверса). На последней разрешённой ноге следующая не открывается — бот
> закрывает весь цикл рынком с меткой `REVERSE_CHAIN_STOP`. Старые ключи
> `reverse_chain_max`/`chain_max_depth` из `config_*.yaml` игнорируются.
> Симуляция на 30 днях live-сделок: лимит 4 ноги даёт примерно +$50…75
> против текущего нуля (глубокие цепочки 5+ ног съедали весь профит).

**Когда цепочка ещё останавливается**: если очередную ногу не удалось открыть (не хватает
маржи, биржа отклонила ордер, сайзинг вернул 0) после исчерпания retry — бот
**принудительно закрывает позицию по рынку** и помечает цикл `REVERSE_CHAIN_STOP` (см. 3.6a).

**Защита от убытка**: `max_position_loss_pct` из `data/global_limits_live.json` (20% в live)
— порог cumulative-loss cap (`bot/cum_loss_cap.py`). Сумма «реализованный PnL цикла +
плавающий PnL» сравнивается с `ref × pct/100`, где `ref` — **текущий баланс** счёта
(`CUM_CAP_REF_MODE=current`, по умолчанию; `fixed` — снимок на старте цепочки). Если баланс
на проверке недоступен или вернул 0 (например `-429` во время резкого движения), cap не
пропускается, а использует **последний известный баланс** в пределах
`CUM_CAP_BALANCE_STALE_SEC` (по умолчанию 3600 с). Порог проверяется перед открытием
каждой новой ноги и на тиках; при срабатывании цикл закрывается рынком с меткой
`REVERSE_CUM_LOSS_CAP`. `reverse_sl_pct=1%` заставляет бота действовать раньше биржевого
backstop `2%`.

**-4400 «only reduceOnly order is allowed»**: это **ограничение Binance
Futures Quantitative Rules на отдельный символ** (символ временно переведён
в режим «только reduceOnly»,
например при слишком большом числе ордеров/отмен), а **не** глобальный запрет
one-way-переворота: разрешены только `reduceOnly`-ордера. Это transient-отказ —
хедж и SL первой ноги откладываются до снятия ограничения, а не закрывают
позицию. Отдельный фикс `6e2a761` (при `-4400` закрывать позицию reduceOnly и
затем открывать новую ногу, ретраи 5×5с) отменён `git revert`.

**Фильтр Reason (декабрь 2026)**: во вкладке **Trades** рядом с фильтром символов
есть выпадающий список Reasoning/причин закрытия. Пункт **«OPEN сейчас (N)»**
показывает все незакрытые позиции и их количество — удобно для решения,
закрывать ли зависшую позицию вручную. Остальные пункты фильтруют по
exit_reason (TP1, SL, REVERSE_BE, REVERSE_BACKSTOP, stale_close и т.д.).

**Где это видно без логов**: дашборд (`scalper-bot.duckdns.org`) показывает
сводку «🔁 Reverse-цепочки» на всех вкладках (активных цепей + последняя нога:
пара, шаг, причина, PnL, время), а во вкладке **Trades** — таблицу
«Reverse-цепочки — последние ноги» с расшифровкой: «нога открыта, цепочка
продолжается» / «выход по TP — цикл закрыт» / «backstop — цикл закрыт».
См. коммит `33c0e0f`.

---

## 4. Работа с API Binance

### 4.1 Клиент

Используется `python-binance` (`AsyncClient`) — асинхронный клиент Binance Futures.

### 4.2 Источники данных

| Тип данных | Endpoint / Метод | Назначение |
|------------|------------------|------------|
| Свечи (klines) | `futures_klines` / `futures_historical_klines` | OHLCV для стратегии и бэктеста |
| Позиции | `futures_position_information` | Контроль позиции, синхронизация |
| Баланс | `futures_account_balance` | Расчёт размера позиции (live) |
| Ордера | `futures_create_order`, `futures_cancel_all_open_orders` | Вход, SL/TP, выход |
| Информация о символе | `futures_exchange_info` | LOT_SIZE, PRICE_FILTER (шаги округления) |
| Тикер | `futures_symbol_ticker` | Текущая цена (для dust, syncing) |
| PnL | `futures_income_history` + `futures_account_trades` | Реальный PnL после закрытия |
| Algo-ордера | `futures_get_open_algo_orders`, `futures_cancel_algo_order` | Очистка algo-ордеров при SL move |

### 4.3 Обработка ошибок и реконнекты

- **Polling**: REST-запрос каждые 10 секунд, `last_seen` защита от дубликатов.
- **Ретраи**: `db_reporter` и `recovery_client` делают 3 попытки с `aiohttp.ClientTimeout(total=5)`.
- **SL placement retry**: 3 попытки с задержкой 1.5с при переносе SL в breakeven.
- **Позиция после входа**: 3 попытки по 1с verify позицию на бирже.
- **Graceful shutdown**: `SIGTERM`/`SIGINT` → `shutdown_event.set()` → очистка lock-файла, закрытие соединений.

### 4.4 Ограничения Binance

- `futures_income_history` хранит данные ~7 дней (fallback на `futures_account_trades` для старых сделок).
- priceProtect=True для STOP_MARKET защищает от всплесков цены.
- `reduceOnly=True` для всех защитных ордеров.

---

## 5. Переменные окружения (ENV)

Создайте файл `.env` в корне проекта на основе `.env.example`:

```env
# ============================================
# Binance API
# ============================================
BINANCE_API_KEY=YOUR_API_KEY_HERE
BINANCE_API_SECRET=YOUR_API_SECRET_HERE

# ============================================
# API Server (Express)
# ============================================
PORT=5000
BOT_DIR=./bot
DATABASE_PATH=./data/bot.db
BOT_PYTHON=
# Полный путь к Python с установленными зависимостями бота (pandas, python-binance ...).
# Используется при запуске ботов из дашборда. Если пустой — API сервер ищет 'python' в PATH
# и проверяет, что у него есть нужные пакеты. На Windows часто требуется явный путь,
# потому что 'python' может указывать на другой интерпретатор без зависимостей.
# Пример: BOT_PYTHON=C:/Users/osdal/AppData/Local/Programs/Python/Python311/python.exe
# AUTO_RESTART_BOTS=true (по умолчанию): если при старте api-server бот был
# is_running=1, но его процесс не выжил (рестарт/падение grid-stack), бот
# поднимается заново (до 3 попыток на символ). "false" отключает авто-рестарт.

# ============================================
# Grid engine (phase 2a/2b)
# ============================================
# Серверный grid-движок: активация, филлы, защита + закрытие/финализация.
# INERT по умолчанию; работает только со строками grids.engine='server'.
# GRID_ENGINE_ENABLED=false
# GRID_ENGINE_INTERVAL_MS=15000
# Сколько минут active-сетка может держать tracked entry-ордера при positionAmt=0
# и пустых fillEntries, прежде чем движок залогирует предупреждение (по умолчанию 120).
# GRID_STALE_ACTIVE_MINUTES=120
# Auto-mode (создание waiting-сеток из символов ботов): по умолчанию выключен.
# GRID_AUTO_ENABLED=false
# Дефолты, применяемые к НОВЫМ сеткам auto-mode (существующие сетки сохраняют свои значения):
# GRID_AUTO_TP_PCT=10
# GRID_AUTO_SL_PCT=2
# GRID_AUTO_EDGE_PCT=2
# GRID_AUTO_GATE=15
# GRID_AUTO_MAX=3
# GRID_AUTO_TOTAL_MAX=10
# GRID_AUTO_ORDER_USD=10
# GRID_AUTO_LEVERAGE=50

# ============================================
# Dashboard / Recovery
# ============================================
DASHBOARD_API_URL=http://localhost:5000/api
RECOVERY_CONFIG_PATH=bot/recovery_config.yaml

# ============================================
# Telegram Notifications (опционально)
# ============================================
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHAT_ID=your_chat_id
TELEGRAM_CONNECT_URL=https://t.me/your_bot?start=connect
TELEGRAM_SUPPORT_USERNAME=your_support_username

# ============================================
# Support Bot (опционально)
# ============================================
SUPPORT_BOT_TOKEN=your_support_bot_token_from_BotFather
SUPPORT_CHAT_ID=your_chat_id
SUPPORT_BOT_MASTER_KEY=base64_32_bytes
SUPPORT_BOT_DB=./support-bot/data/support_bot.db
```

### 5.1 Серверный grid-движок (phase 2a/2b)

Состояние grid-сеток вынесено из localStorage браузера на сервер: таблица `grids` (lazy DDL)
и REST `/api/grids` (list / import / upsert / patch / delete). Движок
(`artifacts/api-server/src/grid-engine.ts`) по умолчанию **INERT**: без
`GRID_ENGINE_ENABLED=true` он не стартует и ничего не трогает, а при включении работает
**только со строками `grids.engine='server'`** — браузерные сетки (`engine='browser'`)
и Python-бот не затрагиваются.

Что делает движок:
- **2a** — активация `waiting`-сетки по касанию середины, опрос филлов активных сеток,
  синхронизация защитных STOP/TP-ордеров;
- **2b** — триггер TP/SL по марк-цене и закрытие стороны по рынку общим close-хелпером
  (`grid-orders-lib.ts`), финализация (`phase='done'|'stopped'`, realized PnL, запись в
  `grid_history`), реконсиляция сработавшей на бирже защиты (`positionAmt === 0` при
  наличии филлов), авто-создание `waiting`-сеток (auto-mode).

Переменные: `GRID_ENGINE_ENABLED` (по умолчанию `false`), `GRID_ENGINE_INTERVAL_MS`
(15000 мс), `GRID_AUTO_ENABLED` (`false`), `GRID_AUTO_MAX` (3 новых сетки за tick),
`GRID_AUTO_TOTAL_MAX` (10 active/waiting), `GRID_AUTO_ORDER_USD` (10), `GRID_AUTO_LEVERAGE` (50),
`GRID_STALE_ACTIVE_MINUTES` (120 — порог лога о «зависшей» active-сетке; движок только
логирует и не аннулирует её автоматически).

Дефолты, применяемые к **новым** сеткам, создаваемым auto-mode: `GRID_AUTO_TP_PCT` (10,
диапазон 0.1..50), `GRID_AUTO_SL_PCT` (2, 0.1..50), `GRID_AUTO_EDGE_PCT` (2, 0.1..50),
`GRID_AUTO_GATE` (15, 1..100). Движок читает их на каждом tick через `envNumber()`/`envInt()`,
поэтому значения можно менять без рестарта; существующие сетки сохраняют собственные
`tpPct`/`slPct`/`edgePct`/`gate`.

Runtime-конфиг auto-mode (без рестарта api-server):

- `GET /api/grid-engine/config` — эффективный конфиг:
  `{ engineEnabled, autoEnabled, autoTpPct, autoSlPct, autoEdgePct, autoGate, autoOrderUsd, autoLeverage, autoMax, autoTotalMax, intervalMs, staleActiveMinutes, restartRequired }`.
- `POST /api/grid-engine/config` — partial body `{ autoEnabled?, autoTpPct?, autoSlPct?, autoEdgePct?, autoGate?, autoMax?, autoTotalMax?, autoOrderUsd?, autoLeverage? }`
  (`autoEnabled` — boolean; `autoTpPct`/`autoSlPct`/`autoEdgePct` 0.1..50, `autoGate` 1..100,
  `autoMax` 0..20, `autoTotalMax` 0..100, `autoOrderUsd` (0..10000],
  `autoLeverage` 1..125; неизвестные поля → 400). Ответ: `{ ok: true, config, applied, restartRequired }`.
- Оба роута защищены `notifyTokenGuard` (заголовок `x-notify-token`, как у `/api/grids`).
- Принятые значения сразу зеркалятся в `process.env` (`GRID_AUTO_ENABLED`, `GRID_AUTO_TP_PCT`,
  `GRID_AUTO_SL_PCT`, `GRID_AUTO_EDGE_PCT`, `GRID_AUTO_GATE`, `GRID_AUTO_MAX`,
  `GRID_AUTO_TOTAL_MAX`, `GRID_AUTO_ORDER_USD`, `GRID_AUTO_LEVERAGE`) — движок читает их через
  `envFlag()`/`envNumber()`/`envInt()` на каждом tick, поэтому изменение действует со следующего tick — и
  персистятся в `data/grid-engine.json` (env-ключи). При старте движка файл подмешивается в
  `process.env` до чтения флагов, поэтому конфиг переживает рестарт; битый/отсутствующий файл
  не роняет старт (только warn).
- `engineEnabled`, `intervalMs`, `staleActiveMinutes` читаются только при старте движка: они не
  принимаются POST-ом и всегда перечислены в `restartRequired`.

Также движок каждый tick делает **orphan sweep**: для `engine='server'` сеток в
`waiting`/`active` читает открытые ордера символа и снимает лимитные ордера с
`clientOrderId`, начинающимся на `grid_`, которых нет в `testnetOrderIds` (остатки
прошлых циклов/удалений). Не более 10 отмен за tick; ошибка отмены не прерывает tick.
Удаление сеток (`DELETE /api/grids/:uid` и `DELETE /api/grids[?phase=]`) сначала
best-effort снимает entry-ордера (`cancelOrderIds`) и защитные STOP/TP
(`cancelAlgoOrderIds`), а затем удаляет строки, возвращая `canceledOrders` и
`cancelErrors`.

---

## 6. Установка и запуск

### 6.1 Python-зависимости

```powershell
cd C:\DATA\bots\replit_scalper
python -m venv venv
.\venv\Scripts\activate
pip install -r bot\requirements.txt
```

### 6.2 Node-зависимости (dashboard + API server)

```powershell
cd C:\DATA\bots\replit_scalper
pnpm install
```

### 6.3 Инициализация БД

```powershell
cd C:\DATA\bots\replit_scalper
pnpm --filter @workspace/api-server run init-db
```

### 6.4 Запуск (Windows PowerShell)

**Вариант A: Ручной запуск (3 консоли)**

```powershell
# Консоль 1: API сервер
cd C:\DATA\bots\replit_scalper
pnpm --filter @workspace/api-server run dev

# Консоль 2: Дашборд
cd C:\DATA\bots\replit_scalper
pnpm --filter @workspace/dashboard run dev

# Консоль 3: Бот (пример для BTC)
cd C:\DATA\bots\replit_scalper\bot
python main.py config_btc.yaml
```

**Вариант B: Автоматический запуск**

```powershell
cd C:\DATA\bots\replit_scalper
.\start-all.ps1
```

Откройте `http://localhost:5173` и нажмите **Start** на нужных ботах.

### 6.5 Запуск ботов (через дашборд)

После запуска API сервера и дашборда:
1. Откройте `http://localhost:5173`
2. Нажмите **Start** на карточке нужного бота.
3. API сервер запустит `python main.py config_<symbol>.yaml` как отдельный процесс.

### 6.6 Остановка

```powershell
# Остановить конкретного бота — кнопка Stop в дашборде
# Остановить все боты — кнопка Stop All & Reload Configs
# Или принудительно:
Stop-Process -Name python -ErrorAction SilentlyContinue
Stop-Process -Name node -ErrorAction SilentlyContinue
```

---

## 7. Логирование

### 7.1 Два логгера

1. **Trade-логи** (`bot/logs/<symbol>.log`):
   - Фильтр `TradeOnlyFilter` — пишет только ключевые события:
     - `Position opened`, `TP1 hit`, `TP2 hit`, `SL hit`
     - `SL moved to breakeven`
     - `[LIVE] Market order placed`, `[PAPER] Would open`
     - `[SYNC] Restored`, `[RECOVERY]`
   - Ротация: 10 MB × 5 файлов (`RotatingFileHandler`).

2. **Events-логи** (`bot/logs/events.log`):
   - Пишет все `INFO+` события для дашборда.
   - Формат: `%(asctime)s [%(symbol)s] %(message)s`.

### 7.2 Уровни детализации

- **Файл (trade)**: `DEBUG` (но фильтр оставляет только trade-события).
- **Консоль (stream)**: `INFO`.
- **Events**: `DEBUG` (все ключевые события).

### 7.3 Пример лога

```
2026-07-21 14:32:01 [LIVE XRPUSDT] INFO Position opened | LONG | entry=0.6234 SL=0.6167 TP1=0.6301 TP2=0.6368 qty=1500.0
2026-07-21 14:35:22 [LIVE XRPUSDT] INFO TP1 hit | price=0.6305 closed_qty=1050.0 remaining_qty=450.0 pnl=11.55 | SL moved to breakeven
2026-07-21 14:41:08 [LIVE XRPUSDT] WARNING SL hit (SL level) | price=0.6167 qty=450.0 pnl=-3.03 total_pnl=8.52
```

---

## 8. Известные проблемы / TODO

### 8.1 Критические

1. **`bot/main.py` строки 342-376 — частичное заполнение**  
   При `real_qty < qty * 0.9` qty корректируется, но `signal.entry_price` не обновляется. TP/SL уровни остаются на основе исходного сигнала, что может привести к расхождению с реальными уровнями на бирже.

2. **`bot/main.py` строки 339-342 — импорт requests внутри функции**  
   `import requests` выполняется внутри `_sync_position_on_start` при каждом вызове. Лучше вынести на уровень модуля.

3. **`bot/position_tracker.py` строка 299 — `_report_tp1` пустая**  
   Метод заглушка (pass), TP1 не репортится в БД. Это может искажать статистику в дашборде, если позиция не доходит до полного закрытия.

### 8.2 Средние

4. **`bot/main.py` строки 1241 — `asyncio.run(main())`**  
   При повторном запуске в том же процессе (например, в Jupyter/IDE) вызовет `RuntimeError: asyncio.run() cannot be called from a running event loop`.

5. **`bot/order_manager.py` строки 558-589 — fallback на userTrades**  
   Парсинг `futures_account_trades` для PnL может быть неточным при сложных сценариях (частичные закрытия,Funding). Рекомендуется полагаться на `futures_income_history` там, где возможно.  
   **Обновлено 18.11.2026:** расхождения закрытых сделок теперь сверяются с биржей отдельным скриптом `bot/reconcile_pnl.py` (см. §19).

6. **`bot/market_data.py` строки 145-148 — `_kline_to_series` не используется**  
   Функция определена, но нигде не вызывается — можно удалить или использовать для WebSocket-адаптера.

7. **`bot/signal_handler.py` строки 35-39 — `asyncio.wait_for` + `run_in_executor`**  
   В Windows `input()` в executor может блокировать event loop при shutdown. Нужно добавить проверку `shutdown_event` внутри wait_for.

### 8.3 Долгосрочные

8. **Отсутствие WebSocket** — используется REST polling (10с). Для снижения задержки можно добавить WebSocket `kline` стрим.
9. **Жёсткая привязка к Binance** — нет абстрактного интерфейса биржи, KuCoin версия (`kucoin/main_kucoin.py`) полностью отдельная.
10. **`recovery_client.py` использует `aiohttp` как опциональную зависимость** — если библиотека не установлена, recovery молча отключается. Лучше явно указывать в requirements.

---

## 9. Зависимости

### 9.1 Python (`bot/requirements.txt`)

| Библиотека | Версия | Назначение |
|------------|--------|------------|
| `python-binance` | >=1.0.19 | Асинхронный клиент Binance Futures |
| `pandas` | >=2.0.0 | Обработка свечей, индикаторы |
| `pyyaml` | >=6.0 | Загрузка конфигов |
| `python-dotenv` | >=1.0.0 | Переменные окружения |
| `websockets` | >=12.0 | WebSocket клиент (задел) |
| `optuna` | >=3.6.0 | Оптимизация параметров стратегии |
| `python-telegram-bot` | >=21.0 | Telegram уведомления |

### 9.2 Node.js (`package.json`)

| Пакет | Назначение |
|--------|-----------|
| `express` | API сервер (порт 5000) |
| `drizzle-orm` + `better-sqlite3` | ORM + SQLite |
| `react` + `vite` + `tailwindcss` | Дашборд |
| `recharts` | Графики PnL |
| `lucide-react` | Иконки |
| `js-yaml` | Парсинг config_*.yaml при init-db |

### 9.3 Системные

- Python >= 3.11
- Node.js >= 18
- SQLite (встроен в Python, для API используется `better-sqlite3`)
- Windows: Arial шрифты для PNG-уведомлений (`C:/Windows/Fonts/arial.ttf`)

---

## 10. Конфигурация

### 10.1 Основной конфиг (`bot/config_<symbol>.yaml`)

```yaml
symbol: "BTCUSDT"
timeframe: "1m"              # основной таймфрейм (1m | 5m | 15m ...)
leverage: 10
risk_pct: 2.0
sl_pct: 0.5                 # SL в % от entry (текущее значение)
tp1_pct: 1.0                # TP1 в % от entry (текущее значение)
tp1_close_pct: 100          # % позиции для закрытия на TP1
tp2_pct: 1.0                # TP2 (>= tp1_pct)
ema_fast: 12
ema_slow: 26
volume_ma_period: 20
volume_multiplier: 1.5
mode: "paper"               # live | paper | backtest
auto_mode: true             # true = без подтверждения
backtest_start: "2026-01-01"
backtest_end: "2026-06-01"
paper_balance: 1000.0
log_file: "logs/bot.log"
  htf_enabled: true
  htf_timeframe: "1h"
  htf_ema_fast: 12
  htf_ema_slow: 51
  htf2_enabled: true
  htf2_timeframe: "15m"
  htf2_ema_fast: 12
  htf2_ema_slow: 26
recovery_max_position_pct: 100.0
fixed_qty: 0.0
margin_pct: 0.0
fixed_notional_usd: 0.0
fixed_risk_usd: 0.0
adx_period: 14
adx_threshold: 0.0          # 0 = отключён
max_open_per_cycle: 0       # 0 = без лимита новых позиций за цикл
signal_cooldown_min: 0      # кулдаун между сигналами (мин), 0 = выкл
# ── Reverse-цепочка ───────────────────────────────────────
reverse_sl_pct: 1.0         # виртуальный SL reverse-ноги, %
reverse_fee_buffer_pct: 0.0 # буфер на комиссии в целевой цене, %
enabled_presets:            # активные пресеты (46 доступно)
  - ema_cross_long
  - ema_cross_short
  # ... остальные пресеты
# ── LLM-фильтр (опционально) ──────────────────────────────
llm_enabled: false          # включить проверку сигналов LLM
llm_mock: false             # true = всегда approve (тест)
llm_api_key: ""             # OpenRouter
llm_model: "llama-3.1-70b-versatile"
llm_fallback_models: ""
llm_confidence_threshold: 0.7
llm_calls_per_min: 20
llm_per_symbol_cooldown_min: 5
llm_backoff_sec: 60.0
llm_short_backoff_sec: 5.0
llm_provider_retry_delay_sec: 1.0
  gemini_api_key: ""
  gemini_model: "gemini-2.0-flash-exp"
  groq_api_key: ""
  groq_model: "groq/compound-mini"
  commission_pct: 0.05       # комиссия биржи (%), вычитается из PnL
```

### 10.2 Recovery конфиг (`bot/recovery_config.yaml`)

```yaml
recovery_enabled: false     # текущее состояние
recovery_bonus_pct: 50
recovery_max_pct: 50
max_positions: 10            # глобальный лимит открытых позиций по всем символам (live: 1 через env, testnet: 10)
loss_streak_trigger: 35      # Число убытков подряд для паузы (глобально по всем монетам)
loss_pause_signals: 5        # Сколько сигналов пропустить, пока активна пауза после серии убытков
pause_timeout_minutes: 120
max_free_debt_usd: 15.0
daily_loss_limit_usd: 100000
```

**Защита от серии убытков (глобальная):**
> ⚠️ **Удалено 03.12.2026.** Блокировка входов после серии убытков отключена; значения `loss_streak_trigger` / `loss_pause_signals` / `daily_loss_limit_usd` в YAML — legacy и ни на что не влияют.
- Счётчик убытков ведётся **по всему портфелю** (все монеты суммируются) — только для отображения.
- Реальный убыток (SL) → `+1`; реальная прибыль (TP1/TP2) → сброс в `0` и снятие паузы.
- При `loss_streak_trigger` убытков подряд включается пауза на `loss_pause_signals` сигналов — новые входы отклоняются с причиной `risk:loss_streak`.
- Симуляция отклонённых сигналов (TP/SL) пишется только в аналитику и **не влияет** на паузу/счётчик.
- Автосброс: через `pause_timeout_minutes` без сделок пауза и счётчик обнуляются.

---

## 11. Вопросы к автору для доработки

1. **Алгоритм выбора монет** — бот торгует одной парой на процесс. Как вы планируете масштабировать на N пар: отдельные процессы, asyncio-луп с несколькими символами, или через дашборд-оркестрацию?
2. **Частичное заполнение ордеров** — при `real_qty < qty * 0.9` бот корректирует qty, но не пересчитывает TP/SL. Как должен поступать бот в этом случае: пересчитывать уровни под реальный entry, или отменять сигнал?
3. **Funding fee / комиссии** — в `get_realized_pnl` учитывается только `REALIZED_PNL + COMMISSION + FUNDING_FEE`. Нужно ли дополнительно учитывать комиссии за открытие/закрытие в `calc_quantity` (сейчас риск считается от entry * sl_pct без комиссий)?
4. **Обработка ликвидаций** — при ликвидации `positionAmt` становится 0, но `get_realized_pnl` может вернуть `None` (если income history уже очищен). Как должен бот фиксировать такой исход: как SL, как отдельный `LIQUIDATION`, или игнорировать?
5. **Сетевые разрывы** — при долгом отсутствии связи биржа может закрыть позицию по SL/TP, но бот не узнает об этом до следующей синхронизации (каждые 12 свечей / 1 час). Нужно ли добавить WebSocket для мгновенного отслеживания ордеров?
6. **Глобальный risk-manager** — сейчас `recovery_client.can_open()` проверяет лимит позиций и паузу после убытков. Хотите ли вы расширить это до Portfolio-level VaR, максимального просадки за день, или ограничения по корреляции между парами?
7. **Дублирование кода KuCoin** — `kucoin/main_kucoin.py` полностью отделён от основного бота. Планируете ли вы унифицировать архитектуру под CCXT, чтобы добавлять новые биржи через адаптер, или оставить KuCoin как отдельный pet-проект?

---

## 12. Ежедневная автоматическая оптимизация

### 12.1 Скрипт `auto-optimize-daily.ps1`

Запускает walk-forward оптимизацию для всех 24 пар и применяет лучшие параметры к `config_*.yaml`.

- Период по умолчанию: 35 дней (`DaysBack=35`)
- Оптимизация: 200 trials × 2 folds через Optuna
- Batch: 2 пары параллельно, `jobs=1` (не грузить CPU живыми ботами)
- После оптимизации: `/api/refresh` → перезапуск ботов на новых параметрах
- Telegram-уведомления на английском: `COMPLETE`, `PARTIAL`, `FAILED`

### 12.2 Walk-forward логика

Период делится на 2 фолда:
- Fold 1: train `[start .. mid]`, test `[mid .. end]`
- Fold 2: train `[mid .. end]`, test `последний отрезок`

Из каждого фолда выбирается лучший набор параметров по `test_pnl`. Затем проверяется на тестовых данных через `run_backtest`. Параметры применяются через `apply_params_to_config`.

### 12.3 Мониторинг

Скрипт пишет лог в `bot/logs/auto-opt_<дата>.log` и статус в `bot/logs/optimization_status.txt`:
- `START` — начало
- `OPT_DONE` — оптимизация завершена
- `PARTIAL` — часть пар не оптимизирована
- `FAILED` — аварийный сбой
- `RESTART_OK` — боты перезапущены

### 12.4 Известные ограничения

- HBARUSDT/NEARUSDT часто падают по таймауту на этапе бэктеста (низкая ликвидность, Binance ограничивает запросы)
- Если daily-скрипт упадёт до финального статуса — проверь `optimization_status.txt` и логи
- Оптимизация не останавливает боты во время работы (они работают на старых параметрах)

---

## 13. Специальные механизмы

### 13.1 Пропуск исторических свечей при старте (`skip_catchup`)

В `bot/market_data.py` добавлен флаг `skip_catchup=True` (по умолчанию для live/paper режимов).

При старте бот:
1. Запрашивает последнюю закрытую свечу у Binance
2. Устанавливает `last_seen` на **последнюю** закрытую свечу (не предпоследнюю)
3. Пропускает все свечи между `last_seen` и текущим моментом
4. Начинает торговлю с **следующей** закрытой свечи

**Эффект:** бот стартует за ~47 секунд вместо 30 минут догоняющего цикла. Индикаторы прогреваются через `get_recent_klines` (200 свечей), поэтому пропуск не влияет на качество сигналов.

### 13.2 Лимит позиций по возрасту

В `artifacts/api-server/src/routes/trading.ts` функция `countOpenPositions()` теперь считает только позиции младше 2 часов:

```ts
const twoHoursAgo = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();
where(sql`is_open = 1 AND entry_time >= ${twoHoursAgo}`)
```

**Зачем:** если позиция висит дольше 2 часов — вероятно, рынок сменил тренд и сигналы от старой позиции блокируют новые. Бот начинает считать, что открыта 0 позиций, и может открыть новую.

### 13.3 Фильтр логов `TradeOnlyFilter`

В `bot/logger.py` включен фильтр, который пропускает в файл только сообщения, содержащие ключевые слова сделок:
- `Position opened`
- `TP1 hit`, `TP2 hit`, `SL hit`
- `[RECOVERY]`
- `[SYNC]`

Остальные служебные сообщения (старт, конфиг, warming up) записываются только в консоль. Для диагностики можно временно отключить фильтр.

### 13.4 Trades-таблицы в дашбордах (Gross / Fees / Net)

Оба дашборда (`artifacts/dashboard` и `artifacts/dashboard-v2`) в таблице сделок показывают
разложение PnL:

- **Gross** — PnL только по цене: `gross = net + fees`; при `|gross| ≤ 0.005` — muted-пометка `≈0`.
- **Fees** — комиссия сделки.
- **Net** — `net = gross − fees`; при `|net| ≤ fees + 0.005` — пометка `≈0` (нетто в пределах комиссий).
- Строка-сводка: `Σ gross · Σ fees · Σ net · breakdown` (BE / backstop / TP / SL).

В grid-UI (`dashboard-v2`) сделки вынесены в отдельную вкладку **Trades**.

---

## 14. Вспомогательные скрипты

### 14.1 `bot/analyze_trades.py`
Скрипт анализа результатов: читает сделки из SQLite (`data/bot.db`) и генерирует отчёт в `ANALYTICS.md`.

```powershell
cd C:\DATA\bots\replit_scalper\bot
python analyze_trades.py
```

Разделы отчёта:
- **Overall Statistics** — Win Rate, PnL (Gross/Net), Profit Factor, Max Drawdown, consecutive wins/losses, Avg Hold Time, Avg Hold TP/SL
- **Stats WITH rejected trades** — статистика включая отклонённые сигналы (loss streak protection, cooldown, cycle limit, preset limit)
- **Stats WITHOUT rejected trades** — только закрытые сделки (классическая статистика)
- **Loss Streaks** — распределение по длине, монеты, пресеты, часовой breakdown
- **Position Sizing** — средний/мин/макс номинал, средний qty
- **Per Coin Statistics** — по каждой монете: trades, wins, losses, win%, PnL, rejected
- **Per Preset Statistics** — по каждому пресету: WR, PnL, avg win/loss, best/worst, avg hold, AvgHold TP/SL, TP/SL Ratio
- **Day-of-Week Distribution** — производительность по дням недели
- **ATR (Volatility) vs PnL** — корреляция ATR с PnL, buckets по ATR%, Commission % of Notional, Max Concurrent Open Positions
- **Signal Funnel** — сколько сигналов прошло через все фильтры
- **Hourly Distribution** и **Preset Performance by Hour** — производительность по часам
- **LLM Statistics** — отклонения по пресетам

Фильтры: `--hours N` (последние N часов), `--start`, `--end`, `--no-write` (только вывод).

### 14.2 `monitor-opt.ps1`
Мониторинг процесса оптимизации: проверяет, что `walk_forward_opt.py` запущен, и пишет статус.

### 14.2a `monitor-bots.ps1`
Мониторинг здоровья ботов каждые 6 часов с отчётом в Telegram:
- Проверяет, что API (`/api/healthz`) доступен
- Для каждой пары проверяет, что бот `is_running` и heartbeat свежий (≤15 мин)
- **Проверяет поступление сигналов** за последние 6 часов через `/api/trades` (секция `[SIGNALS]` в отчёте)
- **Обнаруживает зависшие боты**: сравнивает `current_price` бота с живой ценой Binance Futures (публичный API). Если цена заморожена или сильно отклоняется — бот `is_running`, но не обрабатывает свечи (секция `[Frozen price]`)
- Scheduled task `MonitorBots`: ежедневно в 00:00, 06:00, 12:00, 18:00

### 14.3 `bot/apply_wf_results.py`
Применяет результаты walk-forward оптимизации к `config_*.yaml` вручную (если нужно обойти `auto-optimize-daily.ps1`).

### 14.4 `bot/apply_all_opt.py`
Массовое применение оптимизации ко всем парам.

### 14.5 `bot/apply_margin_pct.py`
Применяет `margin_pct` к конфигам.

### 14.6 `scripts/check_positions.py`
Проверяет открытые позиции на бирже и сравнивает с состоянием бота.

### 14.6 `scripts/check_signals_now.py`
Принудительно проверяет сигналы для всех пар прямо сейчас.

### 14.7 `scripts/fake_channel_messages.py`
Генерирует тестовые сообщения канала для проверки Telegram-уведомлений.

### 14.8 `scripts/test_binance_api.py`
Проверка подключения к Binance API.

### 14.9 `scripts/test_support_bot.py`
Тест support-bot.

---

## 15. Деплой

### 15.1 Windows (PowerShell)

```powershell
# Запуск всех ботов
.\start-all.ps1

# Ежедневная оптимизация (04:00 по расписанию)
.\auto-optimize-daily.ps1

# Мониторинг оптимизации
.\monitor-opt.ps1
```

### 15.2 Scheduled Task

Daily-скрипт регистрируется в планировщике задач Windows:
- Имя: `AutoOptimizeWalkForward`
- Время: ежедневно в 04:00
- Действие: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File "...\auto-optimize-daily.ps1"`

Мониторинг ботов регистрируется в планировщике задач Windows:
- Имя: `MonitorBots`
- Время: ежедневно в 00:00, 06:00, 12:00, 18:00
- Действие: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File "...\monitor-bots.ps1"`

---

## 16. Changelog

> Новейшие изменения (17–19.11.2026: сверка PnL, единый баланс, тесты, доступ с телефона,
> deploy key) собраны в **[§19](#19-сверка-pnl-единый-баланс-и-рабочее-окружение-1719112026)**.

### 2026-10-12 (скрытие rejected, деплой-инструменты, фикс фильтра symbol)

- **Дашборд: rejected-сделки скрыты везде.** `artifacts/dashboard/src/Dashboard.tsx`: `filteredTrades` (два ветвления — «все» и по символу) и `setTrades` фильтруют `status !== "rejected"` плюс внутренние `skip:*` записи. Ранее отсекались только в отдельных местах (PnLChart, countReverses, `/trades/stats`), а таблица и экспорт CSV их показывали.
- **BotCard больше не показывает позицию отклонённого сигнала.** Добавлено состояние `allTradesRaw` — сырой список всех сделок с API. Передаётся в `BotCard`, который перед рендером позиции проверяет, есть ли сделка этого символа с этим `entry_price` и `status === "rejected"`. Передавать отфильтрованный `trades` было бессмысленно: после `setTrades` rejected уже удалены, и проверка никогда не находила бы совпадение.
- **КРИТИЧЕСКИЙ ФИКС: фильтр `symbol` в `GET /api/trades` не работал.** Два `.where()` подряд в drizzle-orm 0.45.2 теряют ПЕРВОЕ условие. Запрос `/trades?symbol=HBARUSDT&limit=10` возвращал сделки всех символов (`{HBAR:3, INJ:2, RENDER:4, TIA:1, ...}`). Последствие: бот в reconciler'е (`bot/main.py:1047`) запрашивал свои открытые сделки, получал чужие и закрывал их ценой своего символа — HBAR (0.0938) получала цену RENDER (2.09), что дало фиктивный убыток −$126 на одной сделке. Теперь все условия собираются в один `.where(and(...))`.
- **`GET /api/trades` возвращал пустой массив при ненулевой БД.** `eq(tradesTable.reject_reason, null)` генерирует SQL `= NULL`, а в SQL сравнение с `NULL` всегда ложно — фильтр молча скрывал все строки. `total` считался отдельным `count(*)` и оставался корректным. Заменено на `isNull(...)`.
- **`tools/smoke_api.py`** — смоук-тест API (только чтение). Проверяет все эндпоинты, которые дёргает дашборд: `/bots`, `/trades` (два варианта), `/trades?symbol=`, `/trades/stats`, `/recovery/config`, `/live/daily-loss`, `/live/drawdown`, `/signals/stats`, `/healthz`, `/trading/check`. Инварианты, не зависящие от baseline: непустой массив `trades` при ненулевой БД; отсутствие rejected и non-null `reject_reason`; **отсутствие чужих символов в ответе на `?symbol=X`**; наличие `own_slot` в `/trading/check` (отсутствует в старом `trading.ts`). Режимы `--save baseline.json` (до деплоя) и `--baseline` (после, со сравнением).
- **`tools/deploy_api.sh`** — безопасный деплой, выполняется на хосте: бэкап старых файлов → baseline смоуком → копирование из `_incoming/` → рестарт api-live/api-testnet → смоук → при FAIL откат из бэкапа и повторный смоук. Бэкап берётся ДО копирования (иначе в бэкап попадёт новый файл и откат восстановил бы сломанную версию). API, не поднявшийся после рестарта, тоже ведёт в откат.
- **`tools/deploy.ps1`** — обёртка одной командой (проверка файлов → опрос ботов → `mkdir -p` + `scp` → вызов `deploy_api.sh` → восстановление ботов). Именно PowerShell, а не bash: bash в этом окружении — WSL, который не исполняет Windows-бинарники (`ssh.exe` → ENOEXEC), а собственный ssh WSL висит на `IdentityFile ~/.ssh/oracle_bot_key`, которого в WSL нет.
- **`docker-compose.yml` переписан.** Были `.env`-строки вне `services:` (ломал YAML), отсутствовал сервис `api-live`, не было якорей. Теперь `x-api-base`/`x-dashboard-base`, `api-live` через `env_file: .env.live` с `MAX_POSITIONS=3`, `api-testnet` с `MAX_POSITIONS=10`.
- **`bot/recovery_client.py`: защита от невалидного `MAX_POSITIONS`.** `int(env_max)` без проверки бросал `ValueError` — причём в `except`-ветке, то есть непойманно, и `readRecoveryConfig()` падала на старте бота. Вынесено в `_env_max_positions()`, возвращающее `None` для пустой строки, нечисла, 0 и отрицательных; fallback берёт значение из `recovery_config.yaml`.
- **Oracle был на устаревшем коде.** На хосте отсутствовали `lib/slotReservations.ts`, `lib/yamlUpsert.ts`, а `trading.ts`, `trades.ts`, `recovery.ts` и пять bot-файлов расходились с локальными. Из-за этого reverse-ноги блокировались лимитом `max_positions` (33 995 блокировок в логе HBAR), а cumulative loss cap не считался (`'OrderManager' object has no attribute 'get_unrealized_pnl'`, `get_balance() got an unexpected keyword argument 'force'`). Синхронизировано; боты перезапущены.
- **Дневной лимит убытка: сброс и разбор причины.** `POST /api/live/daily-loss/reset` дал новый бюджет $10 от текущей точки (`baseline=−124.69`, `delta=0`, `tripped=false`). Важно: reset не обнуляет убыток — −$124.69 остаётся в БД и продолжает влиять на статистику. Причина срабатывания kill-switch оказалась данными, а не реальными потерями: единственная сделка с `pnl=−126.33` имела `exit_price=2.099`, тогда как реальные филлы HBAR — 0.091120…0.100610 (фиксация в пункте про фильтр `symbol`).
- **Осталось на решение оператора:** три записи в БД (`#6310`, `#6313`, и связанные) содержат цены, которых не существовало на бирже. Правка `exit_price`/`pnl` по реальным филлам — это перезапись финансовой истории, поэтому без явного решения не делалась.
- **Тесты:** `cd bot && python -m pytest tests/`; `cd artifacts/api-server && node --experimental-strip-types --test test/slotReservations.test.ts test/yamlUpsert.test.ts`. Смоук: `python3 tools/smoke_api.py --base http://localhost:5001`.
### 2026-10-17 (защита от IP-бана Binance −1003/−429)

- **bot/binance_gate.py (новый) — AccountGate с общим файлом состояния между всеми ботами.**
  - Каждый процесс пишет в свой файл `<prefix>.<pid>.json`, читатели агрегируют (бан = максимум ban_until_ms, вес = самое свежее показание не старше 60 с). Никакой общей записи из многих процессов в один файл.
  - Ворота на `AsyncClient._request`: проверяют перед каждым REST-запросом, пишут использованный вес из заголовка `X-MBX-USED-WEIGHT-1M` и `ban_until_ms` при −1003.
  - Критичные запросы (ордера, отмена, позиция, exchangeInfo, leverageBracket, POST /leverage, GET openOrders, klines limit≥100) проходят всегда, кроме явного бана. Вторичные отбрасываются при превышении веса или бане.
  - Fail-open: при битом/отсутствующем файле работаем как раньше, WARNING раз в минуту.
  - Запись не чаще раза в секунду на процесс (бан — без задержки). Retry-After при 418/429 без даты бана.
- **bot/main.py** — ворота включаются только если `BINANCE_GATE_ENABLED=1` (по умолчанию 0 — поведение как до ворот).
- **bot/market_data.py** — REST-кэш цены записывает время попытки даже при ошибке; не ходит в REST чаще раза в 5 с к одному символу.
- **docker-compose.yml** — `BINANCE_GATE_ENABLED=1` для `api-testnet`, `BINANCE_GATE_ENABLED=0` для `api-live`.
- **bot/tests/test_binance_gate.py** — приведен в соответствие с новой реализацией (заголовки в `client.response`, замена не суммирование, критичные эндпоинты, fail-open).
- **bot/tests/test_binance_gate_realism.py** — без изменений (проходит полностью).
- **bot/tests/test_rest_price_cache.py** — добавлен тест на кэш при ошибке REST (не больше одного запроса за 5 с, даже если все запросы падают).
- **bot/tests/test_dust_per_symbol.py** — создаёт папки логов в самом тесте.


### 2026-10-15 (фикс cumulative loss cap, деплой-инструменты, cleanup битых сделок)

- **Фикс `cum_loss_cap.py`: депозит фиксируется ОДИН РАЗ при старте цепочки.** Раньше `ref = wallet - net_realized` пересчитывался при каждом вызове `evaluate()` (баланс менялся → лимит «уезжал» вниз вместе с убытками). Теперь `ref` фиксируется **один раз** при первом вызове `evaluate()` при старте реверс-цепочки и **никогда не пересчитывается** до полного закрытия цикла (`reset`). Реализовано через флаг `_initialized` и флаг `_in_reverse_chain`. `reset()` вызывается ТОЛЬКО при полном флэте (нет открытой позиции), а не при каждом закрытии ноги.
- **Убраны преждевременные `_CUM_CAP.reset()` в `main.py`.** Раньше `reset()` вызывался при каждом закрытии ноги (hit, tp_close, recovery) — это сбрасывало депозит цепочки между ногами. Теперь `reset()` вызывается **только при полном флэте** (`has_open_position == false`).
- **Добавлен `mark_chain_ended()` + `is_in_chain()`** для корректного управления состоянием цепочки. `reset()` вызывается только при полном флэте.
- **Фикс `eq(col, null)` → `isNull()`** в `trades.ts` (уже был в 10-12, но подтверждён).
- **`tools/smoke_api.py`** — новый инвариант: `trades_sym` проверяет, что `/trades?symbol=X` не возвращает чужие символы (`foreign_rows == 0`).
- **`tools/deploy_api.sh`** — автооткат при FAIL смоука. `FORCE=1` для деплоя фиксов на заведомо сломанном коде.
- **`tools/deploy.ps1`** — обёртка под Windows (PowerShell, Windows OpenSSH). Баг WSL ssh с Windows-конфигом обходён.
- **`bot/recovery_client.py`**: `_env_max_positions()` — безопасный парсинг `MAX_POSITIONS` (пустая строка, нечисло, 0, отрицательные → `None`). Раньше `int(env_max)` без проверки ронял старт бота (`ValueError` в `except`-ветке).
- **Docker Compose**: `api-live` с `env_file: .env.live`, `MAX_POSITIONS=3`; `api-testnet` — `MAX_POSITIONS=10`.
- **Боты live:** 3/3 поднялись после деплоя, kill-switch отпущен (`tripped=false`, `delta=+126.38`).
- **Тесты:** `cd bot && python -m pytest tests/`; `cd artifacts/api-server && node --experimental-strip-types --test test/slotReservations.test.ts test/yamlUpsert.test.ts`. Смоук: `python3 tools/smoke_api.py --base http://localhost:5001`.

---

### 2026-10-12 (скрытие rejected, деплой-инструменты, фикс фильтра symbol)

- **Дашборд: rejected-сделки скрыты везде.** `artifacts/dashboard/src/Dashboard.tsx`: `filteredTrades` (два ветвления — «все» и по символу) и `setTrades` фильтруют `status !== "rejected"` плюс внутренние `skip:*` записи. Ранее отсекались только в отдельных местах (PnLChart, countReverses, `/trades/stats`), а таблица и экспорт CSV их показывали.
- **BotCard больше не показывает позицию отклонённого сигнала.** Добавлено состояние `allTradesRaw` — сырой список всех сделок с API. Передаётся в `BotCard`, который перед рендером позиции проверяет, есть ли сделка этого символа с этим `entry_price` и `status === "rejected"`. Передавать отфильтрованный `trades` было бессмысленно: после `setTrades` rejected уже удалены, и проверка никогда не находила бы совпадение.
- **КРИТИЧЕСКИЙ ФИКС: фильтр `symbol` в `GET /api/trades` не работал.** Два `.where()` подряд в drizzle-orm 0.45.2 теряют ПЕРВОЕ условие. Запрос `/trades?symbol=HBARUSDT&limit=10` возвращал сделки всех символов (`{HBAR:3, INJ:2, RENDER:4, TIA:1, ...}`). Последствие: бот в reconciler'е (`bot/main.py:1047`) запрашивал свои открытые сделки, получал чужие и закрывал их ценой своего символа — HBAR (0.0938) получила цену RENDER (2.09), что дало фиктивный убыток −$126 на одной сделке. Теперь все условия собираются в один `.where(and(...))`.
- **`GET /api/trades` возвращал пустой массив при ненулевой БД.** `eq(tradesTable.reject_reason, null)` генерирует SQL `= NULL`, а в SQL сравнение с `NULL` всегда ложно — фильтр молча скрывал все строки, при этом `total` считался отдельным `count(*)` и оставался корректным. Заменено на `isNull(...)`.
- **`tools/smoke_api.py`** — смоук-тест API (только чтение). Проверяет все эндпоинты, которые дёргает дашборд: `/bots`, `/trades` (два варианта), `/trades?symbol=`, `/trades/stats`, `/recovery/config`, `/live/daily-loss`, `/live/drawdown`, `/signals/stats`, `/healthz`, `/trading/check`. Инварианты, не зависящие от baseline: непустой массив `trades` при ненулевой БД; отсутствие rejected и non-null `reject_reason`; **отсутствие чужих символов в ответе на `?symbol=X`**; наличие `own_slot` в `/trading/check` (отсутствует в старом `trading.ts`). Режимы `--save baseline.json` (до деплоя) и `--baseline` (после, со сравнением).
- **`tools/deploy_api.sh`** — безопасный деплой, выполняется на хосте: бэкап старых файлов → baseline смоуком → копирование из `_incoming/` → рестарт api-live/api-testnet → смоук → при FAIL откат из бэкапа и повторный смоук. Бэкап берётся ДО копирования (иначе в бэкап попал бы новый файл и откат восстановил бы сломанную версию). API, не поднявшийся после рестарта, тоже ведёт в откат. `FORCE=1` — пропустить предварительный смоук, когда деплой и есть исправление.
- **`tools/deploy.ps1`** — обёртка одной командой (проверка файлов → опрос ботов → `mkdir -p` + `scp` → вызов `deploy_api.sh` → восстановление ботов). Именно PowerShell, а не bash: bash в этом окружении — WSL, который не исполняет Windows-бинарники (`ssh.exe` → ENOEXEC), а собственный ssh WSL висит на `IdentityFile ~/.ssh/oracle_bot_key`, которого в WSL нет.
- **`docker-compose.yml` переписан.** Были `.env`-строки вне `services:` (ломал YAML), отсутствовал сервис `api-live`, не было якорей. Теперь `x-api-base`/`x-dashboard-base`, `api-live` через `env_file: .env.live` с `MAX_POSITIONS=3`, `api-testnet` с `MAX_POSITIONS=10`.
- **`bot/recovery_client.py`: защита от невалидного `MAX_POSITIONS`.** `int(env_max)` без проверки бросал `ValueError` — причём и в `except`-ветке, то есть непойманно, и `readRecoveryConfig()` падала на старте бота. Вынесено в `_env_max_positions()`, возвращающее `None` для пустой строки, нечисла, 0 и отрицательных; fallback берёт значение из `recovery_config.yaml`.
- **Oracle был на устаревшем коде.** На хосте отсутствовали `lib/slotReservations.ts`, `lib/yamlUpsert.ts`, а `trading.ts`, `trades.ts`, `recovery.ts` и пять bot-файлов расходились с локальными. Из-за этого reverse-ноги блокировались лимитом `max_positions` (33 995 блокировок в логе HBAR), а cumulative loss cap не считался (`'OrderManager' object has no attribute 'get_unrealized_pnl'`, `get_balance() got an unexpected keyword argument 'force'`). Синхронизировано; боты перезапущены.
- **Дневной лимит убытка: сброс и разбор причины.** `POST /api/live/daily-loss/reset` дал новый бюджет $10 от текущей точки (`baseline=−124.69`, `delta=0`, `tripped=false`). Важно: reset не обнуляет убыток — −$124.69 остаётся в БД и продолжает влиять на статистику. Причина срабатывания kill-switch оказалась данными, а не реальными потерями: единственная сделка с `pnl=−126.33` имела `exit_price=2.099`, тогда как реальные филлы HBAR — 0.091120…0.100610 (фиксация в пункте про фильтр `symbol`).
- **Осталось на решение оператора:** три записи в БД (`#6310`, `#6313`, и связанные) содержат цены, которых не существовало на бирже. Правка `exit_price`/`pnl` по реальным филлам — это перезапись финансовой истории, поэтому без явного решения не делалась.
- **Тесты:** `cd bot && python -m pytest tests/`; `cd artifacts/api-server && node --experimental-strip-types --test test/slotReservations.test.ts test/yamlUpsert.test.ts`. Смоук: `python3 tools/smoke_api.py --base http://localhost:5001`.

### 2026-10-08 (атомарное резервирование слота max_positions)

- **Проблема.** Лимит позиций проверялся по схеме «проверил → открыл»: `/trading/check` читал из БД число строк `is_open=1`, а строка появлялась только после ордера на бирже (секунды). Сигналы ботов синхронны (закрытие свечи), поэтому десятки ботов одновременно видели «свободно» и лимит превышался многократно (на всех путях: обычный вход, relay-вход).
- **Решение.** `POST /api/trading/check` с `reserve: true` проверяет лимит и занимает слот под одной блокировкой (`artifacts/api-server/src/lib/slotReservations.ts`). Занято = символы с открытой принятой позицией в БД ∪ символы с живым резервом. Резерв гасится сам, когда строка появляется в БД, по TTL (`SLOT_RESERVATION_TTL_SEC`, 60 с — если бот упал) или явно через `POST /api/trading/release` (ордер не ушёл). Бот: ранний `can_open()` остаётся информационным, резерв берётся прямо перед `open_position` (`bot/main.py`, обычный вход и relay); если слот уже забрал другой бот — сигнал становится rejected (виртуальная запись), как и при раннем отказе.
- **Reverse не конкурирует за слоты.** Слот привязан к символу: символ, у которого уже есть открытая позиция, лимитом не блокируется. Лимит ограничивает число одновременно открытых позиций (и тем самым резервирует свободный депозит под reverse-шаги), а не сами reverse-ноги. Раньше при `MAX_POSITIONS=1` у единственной открытой позиции reverse-нога видела `positions_open=1 ≥ 1` и блокировалась.
- **Опциональная сверка с биржей** `MAX_POSITIONS_EXCHANGE_CHECK=1` (по умолчанию 0): к занятым слотам добавляются символы с ненулевой `positionAmt` из `positionRisk` (кэш 2 с; при сбое запроса — только БД+резервы). Ловит позиции, которых нет в БД. Учтите: считаются ВСЕ позиции аккаунта (в т.ч. не от скальпера); включать сначала на testnet.
- **`/trading/status`** теперь возвращает `positions_open` (открытые), `positions_reserved` (резервы) и `exchange_check`.
- **Защита от опечатки в `MAX_POSITIONS`:** `Number("abc")` давал `NaN`, а `x >= NaN` всегда `false`, то есть лимит молча отключался. Теперь невалидное значение (нечисло, 0, отрицательное) игнорируется и берётся значение из `recovery_config.yaml`.
- **Фикс `PUT /api/recovery/config`** (тоггл recovery в дашборде). Раньше файл `recovery_config.yaml` целиком перезаписывался тремя ключами: пропадали `max_positions`, `loss_streak_trigger`, `daily_loss_limit_usd`, `max_positions_ignore_after_hours` и все комментарии, а сервер падал на дефолты (`max_positions=2`, `ignore_after_hours=2`, `daily_loss=8`). Теперь точечно обновляются только `recovery_enabled`, `recovery_bonus_pct`, `recovery_max_pct`; запись атомарная (tmp + rename).
- **Совместимость.** Старый бот + новый API: резерв не запрашивается, работает прежняя проверка (но reverse уже не блокируется своим символом). Новый бот + старый API: `reserve` игнорируется, `release_slot` — no-op. Для эффекта обновить нужно оба.
- **Деплой.** Код API смонтирован, но подхватывается при перезапуске контейнера: `docker compose restart api-testnet`. `api-live` перезапускать только по решению оператора: контейнер держит процессы live-ботов, а `AUTO_RESTART_BOTS=false` (боты не поднимутся сами; открытые позиции остаются на бирже со своими SL/TP/backstop).
- **Тесты:** `cd bot && python -m pytest tests/` (клиент резервирования + cum-cap); `cd artifacts/api-server && node --experimental-strip-types --test test/slotReservations.test.ts test/yamlUpsert.test.ts` (в т.ч. 35 одновременных сигналов при лимите 1 → ровно один allowed).

### 2026-10-08 (фиксация MAX_POSITIONS=1 на live)

- **Первичная проблема:** live-боты проверяли лимит позиций у **неправильного API**. В `docker-compose.yml` у сервиса `api-live` отсутствовали переменные `DASHBOARD_API_URL` и `PORT=5001`. Python-код бота (`bot/recovery_client.py:17`) жёстко прописан дефолт `http://localhost:5000/api` (testnet), поэтому live-боты всегда получали `allowed: true` из testnet API (`max_positions: 10`, 2 открытые позиции) и открывали реальные позиции на Binance без ограничений.
- **Фикс первичной проблемы:** добавлены `DASHBOARD_API_URL=http://localhost:5001/api` и `PORT=5001` в сервис `api-live` в `docker-compose.yml`, образ пересобран (`docker compose build api-live`), контейнер перезапущен.
- **Вторая проблема (обнаружена экспериментом 2026-10-08):** даже после фикса `DASHBOARD_API_URL` лимит `MAX_POSITIONS=1` всё равно не работал строго. Причина — `bot/recovery_config.yaml:19` `max_positions_ignore_after_hours: 2`. Функция `countOpenPositions()` (`artifacts/api-server/src/routes/trading.ts:100`) исключала из счётчика позиции старше 2 часов. Позиция `BNBUSDT`, открытая в `05:55`, к `08:40` была старше 2 часов и не учитывалась в лимите; счётчик показывал `0`, и `1000PEPEUSDT` получил `allowed: true`, хотя реально открытых позиций было ≥1.
- **Фикс второй проблемы:** `max_positions_ignore_after_hours: 0` в `bot/recovery_config.yaml`. Теперь `countOpenPositions()` считает **все** открытые позиции без возрастного окна. `/trading/check` корректно возвращает `{"allowed": false, "reason": "max_positions", "positions_open": N}` при `N >= MAX_POSITIONS=1`.
- **Текущее состояние:** после обоих фиксов работают 2 live-бота (`BNBUSDT`, `1000PEPEUSDT`). Оба имеют по 1 открытой позиции. `/trading/check` возвращает `positions_open: 2`, новые входы заблокированы. `ATOMUSDT`, `APTUSDT`, `ARBUSDT`, `FETUSDT` не запущены.
- **Оставшиеся шаги:** (1) дождаться закрытия позиций по SL/TP или закрыть их вручную; (2) очистить фантомные/закрытые позиции в БД; (3) оператор стартует оставшихся ботов из дашборда — новые входы теперь корректно блокируются.

### 2026-10-06 (доработка cumulative loss cap)

- **Закрытие на бирже.** Раньше при срабатывании cap бот только снимал TP/SL и помечал позицию закрытой в трекере — сама позиция на бирже оставалась открытой. Теперь путь тот же, что у `REVERSE_CHAIN_STOP`: market reduceOnly → подтверждение флэта (если не подтверждено — трекер не трогаем и повторяем на следующем тике) → финализация цикла → `recovery.report_result` и счётчик серии убытков.
- **Проверка на каждом тике**, а не раз в свечу: вызывается из `tick_sl_tp_check` (интервал `REVERSE_CUM_LOSS_INTERVAL_SEC`, по умолчанию 1 с) + перед открытием следующей ноги (свежие данные). Реализованный net кэшируется до смены шага цепочки / 30 с, поэтому каждый тик — один REST к позициям.
- **Депозит цикла фиксируется один раз** (`wallet − net_realized` при `REVERSE_CUM_REF_DEPOSIT_USD=0`) и сбрасывается при флэте. Раньше база бралась из текущего баланса и сжималась по мере убытков ($40 → $38.6: лимит $1.93 вместо $2.00).
- **Результат считается со знаком**: `realized + unrealized`; прибыльная нога/плавающий плюс компенсируют убыток (раньше учитывались только отрицательные части).
- **Сбои не маскируются**: если биржевые филлы/позиции/баланс недоступны — проверка пропускается с WARNING (не чаще раза в 60 с), а не считается «убытка нет». Для paper-позиций проверка не выполняется.
- **Метка в статистике**: `exit_reason=REVERSE_CUM_LOSS_CAP`, `cycle_close_reason=cum_loss_cap` (раньше попадало в `REVERSE_MARKET` / `chain_market`). Число ног — `chain_depth`, итог цикла — `cycle_pnl`. Метка добавлена в оба дашборда.
- Логика вынесена в `bot/cum_loss_cap.py`; тесты — `cd bot && python -m pytest tests/test_cum_loss_cap.py` (в т.ч. пример: депозит $40, ноги −0.1, −0.3, −1.0, плавающий −0.6 → закрытие на −2.00).
- Не изменялось: независимый лимит просадки по одной позиции в `artifacts/api-server/src/routes/live.ts` (п. 18.11) — он не видит реализованные убытки прошлых ног и может сработать раньше.

### 2026-10-06
- **Правило запуска live-ботов**: по умолчанию live-ботов не запускаю автоматически при деплое, рестарте стека, редеплое или любом другом изменении кода. Запускаю только по явному запросу оператора. В `.env.live` `AUTO_RESTART_BOTS=false`, `restart_bots.sh` запускается только по явному вызову.
- **Reverse cumulative loss cap (live + testnet)**: добавлен непрерывный контроль суммарного убытка reverse-цепочки. Если `реализованный убыток по закрытым ногам + текущий unrealized` >= `REVERSE_CUM_LOSS_PCT`% от депозита — цикл принудительно закрывается моментально, без ожидания закрытия следующей ноги. Референс депозита: `REVERSE_CUM_REF_DEPOSIT_USD=0` → текущий equity автоматически. Частота проверки: раз в 5 секунд на символ. Кэш сбрасывается после любого закрытия позиции. Логи: `[REVERSE] cumulative loss cap hit | symbol=...`. Причина закрытия: `cum_loss_cap`.
- **Commit/Push**: `124601d` — добавлены env-переменные `REVERSE_CUM_LOSS_PCT`/`REVERSE_CUM_REF_DEPOSIT_USD` в `.env`, `.env.live`, `docker-compose.yml` (оба стека), `bot/config.py` и логика в `bot/main.py` (`_get_cumulative_loss`, `_check_reverse_cum_loss`, проверка в `on_candle` и перед `open_reverse_position`).
- **Деплой на Oracle VM**: обновлён `docker-compose.yml` на `92.5.180.72`, пересобран и поднят `replit_scalper-api-live`. В контейнере подтверждено: `REVERSE_CUM_LOSS_PCT=5`, `REVERSE_CUM_REF_DEPOSIT_USD=0`.
- **Фикс graceful stop**: удалён таймаут `GRACEFUL_STOP_MAX_MIN`; бот теперь ждёт флэт естественным путём (SL/TP/reverse), без принудительного выхода с открытой позицией. Kill-кнопка по-прежнему убивает процесс жёстко.
- **Фикс reverse chain risk check**: перед открытием reverse-ноги добавлена проверка `recovery.can_open()` (`bot/main.py:~1973`). Если `max_positions` достигнут — reverse шаг пропускается, текущая нога закрывается по SL.
- **Фикс relay risk check**: перед relay-входом добавлена проверка `recovery.can_open()` (`bot/main.py:~3404`). Если `allowed: false` — сигнал отклоняется с причиной `risk:<reason>`.
- **Фикс rejected trades**: отклонённые позиции больше не вызывают `order_mgr.open_position()` (`bot/main.py:~2977`). Создаётся только виртуальная запись в БД через `reporter.report_rejected()`, на биржу не лезем.
- **Testnet max_positions**: в `bot/recovery_config.yaml` `max_positions` изменён с `100` на `10` (testnet limit).
- **Dockerfile**: удалён BuildKit cache mount (`--mount=type=cache`) — не поддерживался в Oracle VM, сборка падала. Обычная установка `npm install -g pnpm && pnpm install --frozen-lockfile`.
- **Деплой на Oracle VM**: `docker-compose.yml` синхронизирован с локальным (`PORT=5001`, `DASHBOARD_API_URL=http://localhost:5001/api` добавлены в `api-live`), образ пересобран, контейнер перезапущен.

### 2026-09-19
- **Strict break-even reverse sizing**: `send_qty = held_plan + Qo`, где `held_plan = Qo*|E-S|/|S-P3_plan|`; точная цель выхода от фактического reverse-филла `P* = E_rev ∓ Qo*|E-E_rev|/Qh` (Qh — фактический net reverse qty) — цикл `REVERSE_BE` закрывается в ≈0 минус комиссии (см. 3.6).
- **Метки выходов**: `REVERSE_BE` (плановый TP-лимит исполнен), `REVERSE_BACKSTOP` (биржевой backstop реально исполнился), `REVERSE_MARKET` (bot-initiated market/marketable, ручное или гэп), legacy `REVERSE`, плюс `TP1`/`TP2`/`SL` в `trades.exit_reason`; `refinalize_cycle_after_flat` перезаписывает строку trades по фактическому флэту (см. 3.6a).
- **Комиссии reverse-цикла**: три ноги и оборот ≈2.5–3.5× позиции — «безубыточный» цикл стоит ≈0.04–0.1% оборота (см. 3.6b).
- **Восстановление бота из state**: stop сохраняет state-файл; старт предпочитает сохранённые уровни при совпадении с биржевой позицией, пересчитывает только при расхождении, не делает принудительный market-close при пробитом SL и досоздаёт биржевую защиту (TP limit + `botsl_*` backstop) — см. 3.4a.
- **Runtime-конфиг grid-движка**: `GET|POST /api/grid-engine/config`, персистентность в `data/grid-engine.json`, auto-дефолты `autoTpPct`/`autoSlPct`/`autoEdgePct`/`autoGate`/`autoOrderUsd`/`autoLeverage`/`autoMax`/`autoTotalMax` (см. 5.1, 17.10a); блок `Auto defaults` и переключатель Manual/Auto, пишущий `autoEnabled` в серверный конфиг (см. 17.10b).
- **Trades-таблицы**: в обоих дашбордах колонки `Gross` / `Fees` / `Net` с пометками `≈0`, строка `Σ gross · Σ fees · Σ net · breakdown`; в grid-UI — отдельная вкладка `Trades` (см. 13.4).

### 2026-08-23
- **Rate-limit защита Binance**: добавлен `bot/rate_limit.py` с `with_retry()` для обработки `-1003` (бан IP), `-429` и таймаутов. Все запросы klines в `bot/market_data.py` и прогрев в `bot/main.py` теперь обёрнуты в retry — бот не падает при бане, а ждёт и повторяет.
- **Staggered запуск ботов**: `scripts_start_bots_parallel.py` теперь запускает ботов поочерёдно с паузой 4 сек между стартами. Это предотвращает массовый flood запросов при старте и бан IP.
- **Глобальная защита от серии убытков**: включена в `bot/recovery_config.yaml` (`loss_streak_trigger: 3`, `loss_pause_signals: 5`). При 3 убытках подряд по всему портфелю включается пауза на 5 сигналов. В `artifacts/api-server/src/routes/trading.ts` прибыльная сделка теперь сбрасывает `paused_remaining=0`. В `bot/main.py` добавлено явное тегирование `risk:loss_streak`.
- **HTF 15m**: `htf_timeframe` переключён с `1h` на `15m` в `bot/config.yaml` и всех per-symbol конфигах.
- **HTF2 отключён**: во всех Binance конфигах (`config/binance/*.yaml`) `htf2_enabled` переключён на `false`.
- **Очистка БД**: удалено 1175 записей со статусом `rejected` из `data/bot.db`.

### 2026-08-22
- **Режим по умолчанию изменён с live на paper**: `bot/config.yaml`, `lib/db/src/schema/trades.ts`, `artifacts/api-server/src/init-db.ts` и все `config_*.yaml` (Binance + KuCoin) теперь используют `mode: paper` по умолчанию. Это предотвращает случайную реальную торговлю при запуске.
- **Фикс `KeyError: 'symbol'` в events-логгере**: в `bot/logger.py` добавлен `SymbolInjectFilter`, который подставляет `record.symbol` для формат-строки `%(symbol)s` в `events.log`. Раньше при логировании событий бот падал с `KeyError`.
- **Фикс выбора Python при запуске ботов из дашборда**: в `artifacts/api-server/src/routes/bots.ts` добавлена переменная `BOT_PYTHON` (полный путь к Python с зависимостями) и проверка наличия `pandas`/`python-binance` у кандидата. Раньше API сервер мог запускать ботов через `python` из PATH, у которого не было установлен `pandas` — бот падал с `ModuleNotFoundError: No module named 'pandas'` сразу после старта. Добавлено дебаг-логирование в `bot/logs/api_<symbol>.log` и обработка `spawn`/`exit` событий.
- **Очистка устаревших lock-файлов при старте**: `start-all.ps1` теперь удаляет `bot.lock.*` файлы, оставшиеся после принудительной остановки ботов.
- **Фикс режима rejected-сделок**: `bot/db_reporter.py` и вызовы в `bot/main.py` теперь передают `mode=cfg.mode` при записи отклонённых сигналов в БД. Раньше все rejected-сделки записывались с `mode=live`, даже если бот работал в `paper`.
- **Preset `rsi_bounce_long` переведён в paper**: в `bot/preset_config.py` добавлен `mode: "paper"` для `rsi_bounce_long`, чтобы этот пресет не открывал реальные ордера по умолчанию.
- **Двойной HTF-фильтр (1h + 15m)**: добавлен `htf2_enabled`/`htf2_timeframe`/`htf2_ema_fast`/`htf2_ema_slow`. Сигнал допускается только если оба старших ТФ показывают одинаковый тренд. Все конфиги переведены на `htf_timeframe: 1h` + `htf2_timeframe: 15m`.
- **ATR-based SL с cap 0.65%**: добавлен хелпер `_calc_atr_sl_tp()` в `strategy.py`. SL расширяется до `min(1.5 * ATR%, 0.65%)` только если ATR выше порога, TP = 2 * SL. Применяется в `_make_signal` и per-preset override в `main.py`.
- **Bounce-пресеты повышены до TP=1.0%, SL=0.5%**: `stoch_bounce`, `rsi_bounce`, `bb_bounce` подняты с 0.7/0.35–0.9/0.45 до 1.0/0.5.
- **Защита от серии убытков**: добавлен счётчик `_consecutive_losses` в `main.py`. При 3/5/7 убытков подряд сигналы отклоняются с причинами `skip:loss_streak_3/5/7`. Бот не останавливается.
- **Двойная статистика в аналитике**: в `analyze_trades.py` добавлены `with_rejected` метрики и в `ANALYTICS.md` разделы "Stats WITH rejected trades" и "Stats WITHOUT rejected trades".

### 2026-08-21
- **Telegram live-only**: уведомления (`send_signal`, `send_event`, `send_message`) отправляются только для позиций с `mode=live`. Paper-сделки не шлют ничего в Telegram.
- **Per-preset mode override**: у пресетов в `preset_config.py` можно задать `mode: live|paper`, который имеет приоритет над `cfg.mode`. В `Position`/`Signal` добавлено поле `mode`, `OrderManager` принимает `mode` явно.
- **Tick-based SL/TP**: в `main.py` добавлен фон таск `tick_sl_tp_check()` — каждые 5с опрашивает тикер и вызывает `process_hit()`; свечная проверка и тиковая используют общий обработчик.
- **HTF 15m**: во всех `config_*.yaml` переключен `htf_timeframe` на `15m` (`htf_enabled: true`), что позволяет больше контр-тренд SHORT-сигналов.
- **Аналитика** (`analyze_trades.py` + `ANALYTICS.md`):
  - Добавлены разделы: Position Sizing, Signal Funnel, Day-of-Week Distribution, ATR vs PnL (корреляция + buckets), Concurrent Open Positions, Commission % of Notional.
  - Per-preset: `AvgHold TP`, `AvgHold SL`, `TP/SL Ratio`.
  - Loss Streaks: распределение по длине, монеты, пресеты, часовой breakdown, recent streaks.
  - Поддержка фильтров `--hours`, `--start`, `--end`, `--no-write`.
- **Комиссия**: добавлено поле `commission_pct` в `Config` (0.05%), комиссия вычитается из PnL (net), хранится в колонке `commission` в БД; backfill 349 исторических сделок.
- **Округление SL/TP**: исправлено на 8 десятичных знаков в `strategy.py`, `main.py`, `order_manager.py`.

### 2026-08-19
- **Добавлен LLM-фильтр сигналов** (`llm_client.py`): провайдеры Groq/Gemini/OpenRouter (с fallback-моделями), circuit breaker (429/ошибки), rate limiter, per-symbol cooldown, mock-режим. Интегрирован в `main.py` после лимитов и до `confirm()`. Поля `llm_*` добавлены в `Config` и все `config_*.yaml` (по умолчанию `llm_enabled: false`).
- **Добавлен скрипт анализа** (`analyze_trades.py`): читает `data/bot.db`, генерирует `ANALYTICS.md` — overall/per-coin/per-preset статистика, hourly distribution, LLM-статистика.
- **Добавлена колонка `preset`** в таблицу `trades`; `db_reporter.py` и `position_tracker.py` теперь пишут `preset` и индикаторы (rsi/macd/bb/atr) в сделки, включая rejected.
- **Включены все 46 пресетов** во всех `config_*.yaml` (`enabled_presets`).
- **TP=1%, SL=0.5%** установлены во всех конфигах (`tp1_pct`, `tp2_pct`, `sl_pct`). Исправлены `config_bnb/btc/eth.yaml`, где `tp2_pct < tp1_pct` ломал валидацию.
- **Сняты лимиты на количество сделок**: `max_open_per_cycle: 0` (без лимита), `max_per_preset: 0` в `preset_config.py`, `max_positions: 100000` в `recovery_config.yaml` (0 не работает — сервер падает в дефолт 2).
- **Основной таймфрейм переключён на `1m`** во всех конфигах (был `5m`); HTF переключён на `15m`.

### 2026-08-11
- **Исправлен сбой запуска ботов через API** (`bots.ts`): изменён `spawn` с `detached: true` + `proc.unref()` на `detached: false` + `stdio: ["ignore","ignore","ignore"]` + `windowsHide: true`. Раньше процесс умирал сразу после `start` (`success: true`, но 0 python-процессов). Windows-окна по-прежнему скрыты.
- **Исправлен невалидный API-ключ Binance**: в `bot/.env` были плейсхолдеры `your_binance_api_key_here` вместо реальных ключей → боты возвращали `APIError(-2014)`. Обновлены реальные ключи в `bot/.env`.
- **Исправлен `load_dotenv()` в `main.py`**: теперь ищет `.env` сначала в корне проекта (`../.env`), затем в `bot/.env`, а не только в рабочем каталоге.
- **Доработан `monitor-bots.ps1`**: добавлена проверка поступления сигналов за последние 6 часов (`[SIGNALS]`) и детекция зависших ботов по «замороженной цене» (сравнение `current_price` бота с живой ценой Binance Futures). Scheduled task `MonitorBots`: 00:00/06:00/12:00/18:00.
- Добавлены таймауты на запускные Binance-вызовы в `main.py`, `market_data.py`, `order_manager.py` (`asyncio.wait_for`, 30 сек).

### 2026-08-09
- Добавлен `skip_catchup=True` в `market_data.py` — бот пропускает исторические свечи при старте
- Добавлен 2-часовой лимит позиций в `countOpenPositions()` — позиции старше 2ч не учитываются в `max_positions`
- Добавлены Telegram-уведомления в `auto-optimize-daily.ps1` (COMPLETE/PARTIAL/FAILED)
- Исправлена кодировка Telegram-сообщений на UTF-8
- Исправлен `Get-PairsDoneToday` regex — теперь корректно считает завершённые пары
- Добавлены текстовые fallback-уведомления для TP1/TP2/SL в `main.py`
- Восстановлен `TradeOnlyFilter` после диагностики

### 2026-08-08
- Добавлен `auto-optimize-daily.ps1` с ежедневной walk-forward оптимизацией
- Добавлен scheduled task `AutoOptimizeWalkForward` (ежедневно в 04:00)
- Добавлен `monitor-opt.ps1`
- Добавлены вспомогательные скрипты в `scripts/`
- Добавлены `apply_wf_results.py`, `apply_all_opt.py`, `apply_margin_pct.py`

### Dashboard v2 (rtifacts/dashboard-v2/, порт 5175)
- Отдельный React/Vite дашборд для визуализации: свечной график через lightweight-charts с локальным временем, timeframe-переключение 1h/4h/12h/1d, REST-поллинг цен через /api/ticker/price.
- Поддержка/сопротивление: автоматические уровни по последним локальным экстремумам с маркерами на графике.
- Grid-уровни (L10/L20) по методике acktest_grid_gated.py: диапазон за 8 дней, lo/hi = min(low)/max(high), уровни рисуются только если ADX < gate по 1h или 4h.
- Бейджи ADX < gate в реальном времени для всех 35 пар на 1h и 4h, обновление раз в 60с.
- /api/adx: параллельный расчёт ADX по всем парам из ot/config_*.yaml, кэш 30с, ответ за ~1с.
- Скрипт запуска start_grid.ps1 / start_grid.bat: поднимает API (5000) + dashboard-v2 (5175).

### Новые API-роуты
- GET /api/pairs — список пар из config_*.yaml, Cache-Control: no-store.
- GET /api/history/:symbol?interval=1h|4h|12h|1d — исторические свечи Binance Futures, per-symbol кэш.
- GET /api/ticker/price/:symbol — текущая цена Futures.
- GET /api/adx — ADX(14) по 1h и 4h для всех пар, возвращает {adx, gate, ok}.

### Инструменты бэктеста
- ot/backtest_grid.py — базовая grid-симуляция (arithmetic/geometric, FIFO, комиссия).
- ot/backtest_grid_gated.py — grid + ADX gate (покупки только при ADX < gate, SL по lo).
- ot/backtest_pinbar.py, ot/backtest_exit_modes.py, ot/backtest_range.py — отдельные бэктесты.

---

## 17. Grid-бот (dashboard-v2 + api-server)

### 17.1 Что это и чем отличается от scalper-ботов

Grid-бот — это связка **dashboard-v2 (порт 5175)** + **api-server (порт 5000)**, которая выставляет **реальные ордера на Binance USDⓈ-M Testnet** через роуты `/api/grid-orders/*`. Это **не Python-процесс**: состояние сетки (уровни, лоты, avg, TP, PnL) живёт в браузере, а api-server только подписывает и отправляет запросы к Binance.

> Scalper-боты (`bot/main.py` + `config_*.yaml`, разделы 1–13) — отдельная система. Grid-бот их не запускает, не останавливает и не использует их конфиги.

### 17.2 Двусторонняя сетка

- Уровни **выше `mid`** торгуются только как **SELL**, уровни **ниже `mid`** — только как **BUY**.
- Уровень ровно на `mid` **не торгуется** (пропускается с reason `mid level`).
- Сторона уровня выводится из `midPrice` на сервере (`levels[] + midPrice`); клиент может прислать готовый `orders[]`.

### 17.3 Выходы из позиции (динамический TP)

Для каждой стороны TP пересчитывается каждый тик и жёстко ограничен `mid`, чтобы не уйти на противоположную сторону диапазона:

```
longTp  = min(avgLong  * (1 + tpPct / 100), mid)
shortTp = max(avgShort * (1 - tpPct / 100), mid)
```

- **SL** — на границах диапазона (`lo`/`hi`), выставляется как условный ордер на бирже.
- Закрытие по TP/SL — **реальный MARKET-ордер** с `reduceOnly`.

### 17.4 Защита на стороне биржи (Algo API)

Условные ордера (SL/TP) ставятся **только через Algo API**:

- `POST /fapi/v1/algoOrder` с `algoType=CONDITIONAL`, `triggerPrice`, `closePosition=true`, `workingType=MARK_PRICE`, `clientAlgoId`.
- Обычный `POST /fapi/v1/order` с `STOP_MARKET` / `TAKE_PROFIT_MARKET` для grid-защиты возвращает **`-4120`**, поэтому не используется.
- Защита ставится **только при наличии позиции**; иначе Binance отвечает `-4509`.
- Amend для algo-ордеров отсутствует — смена TP выполняется как **cancel + place**, `algoId` при этом меняется.

### 17.5 Синхронизация TP

- **Авто**: при торговых событиях — первый/новый филл, закрытие стороны.
- **Вручную**: если изменился только `tpPct`, TP на бирже не переставляется автоматически — нужно нажать **Push TP to Binance**.
- Индикатор на дашборде показывает состояние на бирже: **TP on exchange** / **TP not applied**.

### 17.6 Изоляция от scalper-ботов

- `auto_mode` пропускает символы, где уже запущен бот или открыта позиция.
- Ручное создание сетки по «занятому» символу возвращает **409** (`symbol is not in GRID_SYMBOLS`, пауза риска и т.п.).
- Опциональный allowlist `GRID_SYMBOLS`; при активной глобальной паузе торговли (`paused_remaining`) новые grid-входы отклоняются.
- Grid-бот **не вызывает `cancelAll`** — защитные ордера снимаются только по своим `algoId` (`/cancel-stops`).

### 17.7 Rate-limit оптимизации

- **WS mark-price кэш** для цен (`!markPrice@arr@1s`), fallback на REST.
- **ADX-кэш 300 с** + staggered старт по символам (`SYMBOL_STAGGER_MS`), чтобы не флудить klines.
- **Батчированный сбор филлов** (`/fills`) + опрос раз в 30 с.
- **Retry/backoff** на `-1003` / `-429` с ограничением ожидания.

### 17.8 Полный сброс аккаунта

Красный блок **Danger zone** → модалка с **отменяемым 5-секундным отсчётом** → `POST /api/grid-orders/reset` (полная очистка аккаунта на тестнете). Состояние отсчёта — `GET /api/grid-orders/reset-status`; дашборд автоматически очищает локальные сетки, если серверный `resetAt` новее локально запомненного.

### 17.9 Запуск и ENV

```powershell
cd C:\DATA\bots\replit_scalper
.\start_grid.ps1
```

Обязательные переменные окружения:

| Переменная | Назначение |
|------------|-----------|
| `BINANCE_TESTNET=true` | Grid-роуты работают только против Testnet |
| `GRID_ORDERS_ENABLED=true` | Явно разрешает серверные grid-роуты |
| `NOTIFY_TOKEN` | Токен для мутирующих роутов (fail-closed; без него — `503`) |
| `GRID_SYMBOLS` (опц.) | Allowlist символов через запятую; пусто = без ограничений |

Дашборд отправляет токен из `VITE_NOTIFY_TOKEN` в заголовке `x-notify-token`.

### 17.10 Основные API-роуты (`/api/grid-orders`)

| Метод | Роут | Назначение |
|-------|------|-----------|
| POST | `/create` | Создать двустороннюю сетку |
| POST | `/stop` | Снять защитный STOP |
| POST | `/tp` | Переставить TP (cancel + place) |
| POST | `/cancel-stops` | Снять все grid-стопы по своим algoId |
| POST | `/cancel` | Отменить ордера сетки |
| POST | `/fills` | Батч-сбор исполнений |
| POST | `/close` | Реальное закрытие позиции (MARKET, reduceOnly) |
| GET | `/open-algo` | Открытые algo-ордера |
| POST | `/algo-status` | Статус algo-ордеров |
| POST | `/reset` | Полный сброс тестнет-аккаунта |
| GET | `/reset-status` | Метка последнего сброса |

Плюс `GET|POST|DELETE /api/grid-history` — история сеток (таблица создаётся лениво).

### 17.10a Runtime-конфиг grid-движка (`/api/grid-engine`)

| Метод | Роут | Назначение |
|-------|------|-----------|
| GET | `/api/grid-engine/config` | Текущий эффективный конфиг auto-mode (`engineEnabled`, `autoEnabled`, `autoTpPct`, `autoSlPct`, `autoEdgePct`, `autoGate`, `autoOrderUsd`, `autoLeverage`, `autoMax`, `autoTotalMax`, `intervalMs`, `staleActiveMinutes`, `restartRequired`) |
| POST | `/api/grid-engine/config` | Partial-обновление `{ autoEnabled?, autoTpPct?, autoSlPct?, autoEdgePct?, autoGate?, autoMax?, autoTotalMax?, autoOrderUsd?, autoLeverage? }`; применяется на следующем tick, пишется в `data/grid-engine.json` |

Оба роута требуют `x-notify-token` (`notifyTokenGuard`). Персистентный файл
`data/grid-engine.json` хранит env-ключи (`GRID_AUTO_*`) и подмешивается в `process.env`
при старте движка, поэтому переключатель auto-mode с дашборда переживает рестарт
api-server. Поля `engineEnabled`, `intervalMs`, `staleActiveMinutes` меняются только
через `.env` + рестарт и всегда возвращаются в `restartRequired`.

### 17.10b Auto defaults и переключатель Manual/Auto

- В server-режиме дашборд показывает блок **Auto defaults** — дефолты для **новых** авто-сеток:
  `autoTpPct` (10), `autoSlPct` (2), `autoEdgePct` (2), `autoGate` (15), `autoOrderUsd` (10),
  `autoLeverage` (50), `autoMax` (3), `autoTotalMax` (10). Шесть редактируемых полей правятся
  локально и отправляются **одним Apply** (`POST /api/grid-engine/config`); `autoMax`/`autoTotalMax`
  показываются в строке статуса. Существующие сетки сохраняют собственные значения.
  `engineEnabled` / `intervalMs` / `staleActiveMinutes` — только на старте (`restartRequired`).
- Переключатель **Manual / Auto** в server-режиме пишет `autoEnabled` в конфиг движка
  (применяется на следующем tick, optimistic + откат при ошибке). Раньше он влиял только на
  браузерный движок.

### 17.11 Известные ограничения

- `closePosition=true` закрывает **всю нетто-позицию**, а не только лоты конкретной сетки.
- Триггеры считаются по **MARK_PRICE**, а не по последней цене (last price).
- При перестановке TP есть короткое окно **cancel + place**, в которое TP на бирже отсутствует.
- Signal-based fallback-закрытия работают только пока **открыт браузер**; серверная защита (STOP/TP на бирже) продолжает действовать и при закрытом браузере.


## 18. Live-контур, вариант B (ступенчатая цель) и лимиты риска (29.09.2026)

### 18.1 Две среды
- **testnet**: боты `bot/configs/testnet/config_<sym>.yaml`, БД `data/bot.db`, API :5000, дашборд :5173.
- **live**: боты `bot/configs/live/config_<sym>.yaml`, БД `data/bot_live.db`, API :5001, дашборд :5176 (`start_live.ps1`).
- Старые `bot/config_*.yaml` удалены — конфиги только в `bot/configs/<env>/`.
- Relay: testnet публикует сигналы в live-API (`SIGNAL_RELAY_URL`); live-боты с `relay_only=1` только потребляют.
- **Важно**: для testnet задан `DASHBOARD_API_URL=http://localhost:5000/api`. Без него `bot/main.py` по умолчанию ходил на `:5001` (live) и читал чужие флаги `relay_only` — из-за этого торговали только символы с `relay_only=0` в live-БД.

### 18.16 Переезд на Oracle Cloud Free Tier (02.10.2026)

Полная инструкция — в **[ORACLE_MIGRATION.md](ORACLE_MIGRATION.md)**. Кратко:

- **Free tier урезан** (с 15.06.2026): A1 — это **2 OCPU / 12 ГБ**, не 4/24. Больше
  лимита Oracle отключает. Home region выбирается навсегда.
- **Idle-reclamation**: за 7 дней при CPU/сеть/памяти < 20% инстанс могут остановить.
  Нужен `deploy/oci/keepalive.sh` в cron раз в 10 минут.
- **Reserved public IP** обязателен: ephemeral IP меняется при остановке, а ключи
  Binance в `.env.live` под IP-whitelist.
- **Наружу открывать только SSH** (22). Дашборды и API — через SSH-туннель:
  `ssh -L 5176:localhost:5176 -L 5173:localhost:5173 -L 5001:localhost:5001 -L 5000:localhost:5000 ubuntu@<IP>`.
- Вспомогательное: `deploy/oci/bootstrap-ubuntu.sh` (Docker, swap, log rotation),
  `deploy/oci/trading-bot.service` (автостарт стеков и live-ботов после ребута),
  `stack.sh` (Linux-лаунчер, аналог `start_docker.ps1`).

### 18.1a Запуск стеков (02.10.2026)

Оба стека независимы: своя БД, свои конфиги, свои логи/стейт/локи (`BOT_ENV` в именах
файлов), свои порты. Держатся одновременно.

| стек | API | дашборд | БД | конфиги | ключи |
|---|---|---|---|---|---|
| testnet | :5000 | :5173 (обычная тема) | `data/bot.db` | `bot/configs/testnet/` | `.env` (`BINANCE_TESTNET=true`) |
| live | :5001 | :5176 (красная тема, вкладка LIVE) | `data/bot_live.db` | `bot/configs/live/` | `.env.live` (`BINANCE_TESTNET=false`) |

Локально (PowerShell):
```powershell
.\start-all.ps1     # testnet: API 5000 + дашборд 5173
.\start_live.ps1    # live:    API 5001 + дашборд 5176 (--mode live)
```

Docker:
```bash
docker-compose up -d                                        # оба стека
docker-compose up -d api-testnet dashboard-testnet          # только testnet
docker-compose up -d api-live dashboard-live                # только live
docker-compose build && docker-compose up -d                # после правок кода
docker-compose logs -f api-live
docker-compose down
```

После перезагрузки компьютера — одна команда:
```powershell
.\start_docker.ps1                     # Docker Desktop -> контейнеры -> Arm+Start live-ботов
.\start_docker.ps1 -LiveSymbols BTCUSDT,ETHUSDT
.\start_docker.ps1 -NoLiveBots         # только стеки, ботов не трогать
```

Особенности:
- Testnet-боты поднимаются автоматически (`AUTO_RESTART_BOTS` по умолчанию `true`).
  Live — нет: в `.env.live` `AUTO_RESTART_BOTS=false`, это намеренно (реальные деньги
  не должны поехать торговать без явного Start), а `desiredRunning` живёт в памяти
  процесса и после перезапуска API пуст. Поэтому live-ботов поднимает
  `start_docker.ps1` либо кнопка Start в live-дашборде.
- Каждый api-сервер спавнит ботов **внутри себя** (кнопка Start в дашборде), поэтому
  `DASHBOARD_API_URL` из `.env`/`.env.live` (`localhost:500X`) работает и в Docker.
  В live `REQUIRE_ARM=true` — сначала Arm, потом Start.
- В Docker `node_modules` живут в образе, наружу монтируются только `bot/`, `data/`,
  `logs/`, `.env*` и `artifacts/dashboard/src`. Иначе контейнер переустанавливал бы
  Linux-зависимости в общий каталог на хосте и ломал бы локальный pnpm.
- Релей testnet → live в Docker идёт по имени контейнера:
  `SIGNAL_RELAY_URL=http://api-live:5001/api`.
- В образе есть `procps`: api-сервер перечисляет PID ботов через `ps`, а бот так же
  проверяет владельца lock-файла.


### 18.2 Сайзинг (приоритет)
`position_size_usd` → `position_size_pct` (live, % свободной маржи `availableBalance`) → `LIVE_DEFAULT_MARGIN_USD` → `margin_pct` → `fixed_notional_usd` → `fixed_qty` → `fixed_risk_usd` (testnet) → `risk_pct`.
Потолки: `max_position_notional_usd`, `max_position_pct_equity`, `availableBalance×leverage×0.95`, bracket-cap; снизу — MIN_NOTIONAL.

### 18.3 Reverse-цепочка
- Unified fee/profit-aware сайзинг: цель `T = P·(1±w)`, совокупное нетто `S_total` считается так, чтобы цикл вышел в безубыток с учётом комиссий. Лимита глубины цепочки нет — единственный ограничитель `max_position_loss_pct`.
- **Вариант B** (`REVERSE_STEP_DOUBLING=true`, включён и на testnet, и на live): цель по шагу `0.5, 0.5, 1, 2, 4, 8 %…` (шаги 0–1 базовые, далее ×2), виртуальный SL = цель + 0.3 % (чтобы TP оставался достижимым, P(TP)≈50 %+). Реализация — `reverse_w_pct_for_step` / `reverse_sl_pct_for_step` в `bot/config.py`.
- Исправления:
  - при недоступности биржевого entry берётся entry трекера (иначе `A=0` → `U_eff=0` → крошечный хедж и цикл закрывался в минус);
  - `net_realized` fallback на `reversed_from_pnl`;
  - для `step>0` legacy-сайзинг запрещён;
  - крупный хедж разбивается на несколько market-ордеров ≤ биржевого `maxQty` (сплит) с учётом MIN_NOTIONAL (`_place_market_split`);
  - биржевой backstop ставится от **виртуального SL** (а не от входа), т.к. SL ступенчатый.

### 18.4 Лимиты риска (live)
> **Актуально на 03.12.2026.** Дневной лимит убытка и пауза после серии убытков **удалены из гейта
> входов** (`/api/trading/check`). Единственный лимит убытка — глобальный `max_position_loss_pct`
> (убыток конкретной позиции) из `data/global_limits_<env>.json`, его применяет сам бот.
> Ниже — историческое описание старых механизмов.
- **Дневной лимит** `LIVE_DAILY_LOSS_LIMIT_USD=10`: net за UTC-сутки ≤ −$10 → `stopAllBots()` + `flattenAll()` («заморозка»), `artifacts/api-server/src/routes/live.ts`.
- **Просадка** `LIVE_MAX_DRAWDOWN_PCT=5`: просадка от **максимума баланса** (high-water mark, `data/live_drawdown_peak.json`) ≥ 5 % → закрытие **одной самой убыточной** позиции (`bot/close_worst.py`, market reduceOnly), **без остановки ботов**. Проверка каждые 20 с, кулдаун 5 мин.
  - Референс: `LIVE_DEPOSIT_USD=0` → пик баланса; `>0` → фиксированный депозит.
- **Синк времени Binance**: `syncBinanceTime()` + `recvWindow=60000` в `artifacts/api-server/src/grid-orders-lib.ts` — без него подписанные запросы падают с `-1021` и лимиты не срабатывают.

### 18.5 Диагностика
- `bot/logs/<env>/<sym>_diag.log` — `WARNING+` и reverse/chain события (не зависит от захвата stdout бота API-сервером).
- `trades.cycle_close_reason` — причина завершения reverse-цикла: `chain_tp` (TP обратной ноги), `chain_backstop`, `chain_max`, `chain_failed` (следующая нога не открылась), `chain_market`.
- В дашборде (вкладка Live) показываются дневной лимит и просадка.

### 18.6 Прочее
- Watchdog пропажи свечей: `WATCHDOG_SHUTDOWN` (по умолчанию `false` — бот не самоостанавливается).
- Первый reverse: до 3 ретраев (транзиентные `-4164`/`-2027`).
- Дашборд: header карточки бота — `flex-wrap`, чтобы кнопка Start/Stop не пропадала у ботов со `stop_reason`.
- Скрипты: `bot/close_all.py` (флэт всех позиций), `bot/close_worst.py` (закрыть одну самую убыточную), `bot/cycle_stats.py` (статистика циклов), `start_live.ps1` (запуск live-контура).

### 18.7 Рантайм-сверка позиции (анти-фантом)
- `_flat_position_reconciler` (`bot/main.py`, таск каждые 60с): если трекер держит позицию, а биржа **флэт** — финализирует запись сделки (`trades.is_open=false`) и чистит стейт, чтобы дашборд не показывал фантомные открытые позиции.
- **Исключение — реверс-нога, закрытая биржевым backstop.** Такой флэт не обрывает цепочку: reconciler определяет причину (`REVERSE_BACKSTOP`), закрывает ногу тем же путём, что свечной `POSITION_SYNC`, и открывает следующую ногу, если позволяют лимит глубины `max_chain_legs` и cum-loss cap (см. §32). Если следующая нога не открылась — сделка остаётся корректно закрытой с `REVERSE_BACKSTOP`.
- Осиротевшие дубли открытых строк по тому же символу (без своей позиции на бирже) закрываются как `stale_close` с `pnl=0`, чтобы не дублировать в них PnL активного цикла.
- Безопасность: `_get_real_position_qty` → `-1` при сбое опроса (пропускаем), `0` — точно нет позиции (закрываем), `>0` — позиция есть. Проверяются **обе** стороны (LONG и SHORT); позиция, открытая менее 120с назад, не трогается.
- Зачем: позиция может закрыться **вне бота** (биржевой backstop/флэт/вручную, либо пока процесс перезапускали) — стартовая сверка ловила это только при рестарте, из-за чего в дашборде оставались «открытые» строки без позиции на бирже.

### 18.8 Ускоренная обработка виртуального SL/TP
- `tick_sl_tp_check` (`bot/main.py`) теперь просыпается **сразу на каждом обновлении цены** (событие `price_event`, приходит от `markPrice@1s`/kline) с полом в 1с — вместо фиксированных 5с. Виртуальный SL/TP срабатывает быстрее и меньше зависит от интервала и сетевого лага (снижает риск, что биржевой backstop сработает раньше реверса).

### 18.9 Защёлка просадки (анти-черн) и закрытие только убыточных позиций
> **Обновлено 11.11.2026:** `checkMaxDrawdown()` в `live.ts` больше не закрывает позиции (ранний
> `return`). Второй ограничитель убран намеренно: убыток позиции контролирует сам бот по глобальному
> `max_position_loss_pct` (§19.6–19.7). Описание ниже — история механизма, не текущее поведение.
- `checkMaxDrawdown` (`artifacts/api-server/src/routes/live.ts`) теперь срабатывает **однократно на «заход»**: при `dd ≥ LIVE_MAX_DRAWDOWN_PCT` закрывает худшую позицию и ставит `armed=false`; повторно **не** закрывает, пока просадка не восстановится ниже порога (`armed=true`). Состояние `{peak, armed}` хранится в `data/live_drawdown_peak.json`.
  - Зачем: без защёлки механизм закрывал «худшую» позицию **каждые 5 мин** → бот тут же открывал новую → черн и серия мелких потерь (в БД выглядели как `stale_close`).
- `bot/close_worst.py` закрывает **только убыточные** позиции (`uPnL < 0`); прибыльные не трогает.
- Пояснение к серии `stale_close` в live: позицию закрывал **API** (`reduceOnly` market), а не бот, поэтому бот не фиксировал закрытие сам — `_flat_position_reconciler` затем финализировал запись как `stale_close` (маленький минус = комиссия + небольшое движение на малых позициях).

### 18.10 Просадка считается от ТЕКУЩЕГО баланса (не от пика/первоначального)
- `checkMaxDrawdown` (`artifacts/api-server/src/routes/live.ts`): референс = **текущий `totalWalletBalance`**, который сам обновляется после каждой сделки. Просадка = открытый (нереализованный) убыток от текущего депозита:
  `dd% = (-totalUnrealizedProfit / totalWalletBalance) * 100`.
- При `dd% ≥ LIVE_MAX_DRAWDOWN_PCT` закрывается **одна самая убыточная** позиция (`close_worst.py`, только `uPnL < 0`), не чаще раза в минуту.
- High-water mark / «пик» / первоначальный депозит больше **не используются** (файл `data/live_drawdown_peak.json` не нужен).
- Пример: баланс $43 → порог 5% = $2.15 открытого убытка; прошла сделка, баланс стал $44 → порог = $2.20. База «едет» вместе с балансом.
- `GET /api/live/drawdown` отдаёт `wallet`, `upnl`, `equity`, `reference`(=wallet), `drawdown_pct`, `threshold_pct`.

### 18.11 Просадка считается ПО КАЖДОЙ позиции отдельно
- `checkMaxDrawdown` (`artifacts/api-server/src/routes/live.ts`): для каждой открытой позиции
  `loss% = (-unrealized_position / wallet) * 100`, где `wallet` = текущий `totalWalletBalance` (меняется вместе с балансом после сделок).
- Если у **конкретной** позиции `loss% ≥ LIVE_MAX_DRAWDOWN_PCT` (5%) — закрывается **именно эта** позиция (`close_worst.py <SYMBOL>`: cancel orders + market reduceOnly; только убыточные), не чаще раза в минуту на символ.
- **Никакого суммирования между позициями и никакого пика**: база — всегда текущий депозит.
- Пример: баланс $43 → порог 5% = $2.15 убытка по одной позиции; баланс стал $44 → порог = $2.20.
- `GET /api/live/drawdown` отдаёт `wallet`, `drawdown_pct` (= максимальный `loss%` по позициям), `worst_symbol`, и `positions[]` со `loss_pct` по каждой позиции.

### 18.12 Ограничение нотионала live-позиций (`max_position_notional_usd: 120`)
- Во всех live-конфигах задан `max_position_notional_usd: 120` — жёсткий потолок нотионала позиции/ноги цепочки (в дополнение к `max_position_pct_equity` и `availableBalance×leverage×0.95`).
- Зачем: при сбое связи (DNS/offline: `getaddrinfo failed`, `fetch failed`) ни бот (виртуальный SL), ни API‑лимит просадки не могут достать до Binance, и позиция защищена только биржевым backstop. Потолок нотионала ограничивает возможную потерю в таком случае (~2% × cap ≈ $2.4).
- Ёмкость цепочки при cap $120 (base ~$10): ~2 шага — base $10 → step0 ~$28 → step1 ~$120; step2 ~$187 уже режется (clamp). Для 3 шагов нужен cap ~$200.

### 18.13 Нотионал live поднят до $200
- Во всех live-конфигах `max_position_notional_usd: 200` (было 120).
- Ёмкость цепочки: ~3 шага (base ~$10 → step0 ~$28 → step1 ~$120 → step2 ~$200; step3 ~$398 режется).
- Потеря при сбое связи ограничена ~`2% × $200 ≈ $4` (вместо ~$8 без cap).

### 18.14 Отключён notional cap; мягкая остановка доводит цепочку; прототип loss-cap backstop
- Во всех live-конфигах `max_position_notional_usd: 0` (cap отключён). Причина: жёсткий $200 не давал реверс-ноге набрать объём для выхода в безубыток → цикл закрывался в минус (`chain TP leaves cycle negative ... capped=True`). Остаются потолки `available margin × leverage × 0.95` и биржевой bracket.
- Мягкая остановка (Stop): блокируются только **новые независимые входы** (свои `bot/main.py` + relay `_relay_entry`); текущая reverse-цепочка **доводится штатно** (на SL открывается новая нога), бот выходит при флэте. Убраны оба блока форс-флэта (`REVERSE_SKIP`/`REVERSE_CHAIN_STOP` по `_stop_requested`).
- API: `resetStaleRunningBots` помечает мёртвых ботов с `stop_requested=1` как остановленных и **не** поднимает их (`autoRestartBots` пропускает) — рестарт API больше не отменяет Stop (`artifacts/api-server/src/index.ts`, `routes/bots.ts`).
- Бот: перед отменой фоновых задач ждём завершения `tick_task` (`SHUTDOWN_FINALIZE_GRACE_SEC`, 20с), чтобы не терять close-PATCH и не плодить фантомные `is_open=1` (`bot/main.py`).
- Прототип loss-cap backstop (`REVERSE_LOSSCAP_ENABLED/PCT/REF_DEPOSIT_USD`): на каждом реверсе считается цена, при которой убыток ЦИКЛА = `pct%` реф-депозита, триггер клэмпится так, чтобы не оказаться раньше виртуального SL; логи `[LOSSCAP]` с `worst%`/`attainable`. `ENABLED=false` — только логи; `true` — ставит `STOP_MARKET closePosition` по расчётному триггеру (`bot/order_manager.py:cycle_loss_cap`, `bot/main.py`).

### 18.15 Периодический авто-рестарт ботов + диагностика сети + ускорение старта API
- **Периодический авто-рестарт** (`routes/bots.ts`, `index.ts`). Раньше боты поднимались только при старте API: упавший бот оставался выключенным до ручного Start. Появилось множество `desiredRunning`:
  - `Start` и стартовый `autoRestartBots` добавляют символ в `desiredRunning`;
  - `Stop` (мягкая остановка), `Kill`, `stop-all`, `DELETE` — **убирают** (осознанная остановка не отменяется);
  - `restartDesiredBots()` раз в 30с поднимает только символы из `desiredRunning`, у которых умер процесс и которые `armed` и без `stop_requested`;
  - троттлинг против цикла рестартов: кулдаун `AUTO_RESTART_DEAD_COOLDOWN_MS` (90с) и лимит `AUTO_RESTART_MAX_ATTEMPTS` (5) в окне `AUTO_RESTART_WINDOW_MS` (30 мин);
  - уважает `AUTO_RESTART_BOTS` (в `.env.live` он `false` → на live авто-рестарт выключен по конфигурации).
- **Диагностика сетевых сбоев** (`bot/order_manager.py`, `bot/market_data.py`): сообщения вида `[LIVE] Could not fetch position info:`, `[PRICE] REST ticker failed …`, `[WS] socket error …` печатали пустую строку (у части исключений `str()` пуст), из-за чего сбои связи было невозможно диагностировать. Теперь логируется `type(e).__name__: e!r`.
- **Ускорение старта/рестарта API** (устранение O(n) вызовов PowerShell):
  - `findBotPid` больше не запускает `Get-CimInstance Win32_Process` на каждый вызов — перебор процессов кэшируется на 3с (`getAllBotPidsCached`);
  - `resetStaleRunningBots` делает **один** перебор процессов вместо перебора на каждого бота (было ≈4с × 40 ≈ 3 минуты простоя, из-за чего `app.listen` не открывался);
  - интерпретатор python резолвится один раз и кэшируется в `cachedPythonCmd` (`hasDeps` = `execSync` с импортом `pandas`+`binance` больше не выполняется на каждый старт бота);
  - если перебор процессов не удался (`tryFindAllBotPids` вернул `null`), stale-ресет пропускается, чтобы не пометить живых ботов остановленными.

### 18.17 Исправления 2026-10-16 (Oracle live: сделки не открывались, боты не запускались)

#### 18.17.1 `bot/cum_loss_cap.py` — отсутствовал метод `reset`
- **Симптом:** Боты запускались, но при закрытии каждой свечи падали с `AttributeError: 'CumLossCap' object has no attribute 'reset'`. Торговля не шла, код exits code=1.
- **Причина:** Метод `reset(symbol)` вызывался в `should_close` (строка 220) и `mark_chain_ended`, но не был объявлен в классе `CumLossCap`.
- **Исправление:** Добавлен метод `reset(symbol)` в класс `CumLossCap` — сбрасывает `_ref`, `_initialized`, `_in_reverse_chain`, `_realized`, `_ts`, `_warn_ts` для указанного символа.

#### 18.17.2 `artifacts/api-server/src/routes/trades.ts` — коррупция файла (unaired characters, сломанные строковые литералы)
- **Симптом:** API-сервер не стартовал: `SyntaxError: Unterminated string literal` и `Unexpected ","` при парсинге `trades.ts`.
- **Причина:** Файл скопировался с повреждёнными символами (пропущенные кавычки `return ";` вместо `return "";`), сломанные регулярные выражения `replace(//g, '')`, сломанный тип аннотации `Map<string, { ... }>`, сломанные `replace(/\\g, '')`.
- **Исправление:** Файл заменён на исправленную версию с репозитория хоста.

#### 18.17.3 `artifacts/api-server/src/botPaths.ts` — `configPath()` возвращал относительный путь
- **Симптом:** Живые боты запускались процессами, но API-сервер в reconcile-цикле не находил их (`[reconcile] <symbol>: no live process — marked stopped`) и помечал остановленными.
- **Причина:** `configPath()` возвращал относительный путь `configs/live/config_*.yaml`, а процесс запускался с абсолютным путём через `BOT_CONFIG_DIR`. Совпадение `cmd.includes(BOT_CONFIG_DIR)` не находилось.
- **Исправление:** `configPath()` возвращает `path.join(BOT_CONFIG_DIR, configFileName(symbol))` — полный абсолютный путь, совпадающий с командой запуска процесса.

#### 18.17.4 `docker-compose.yml` — отсутствовала переменная `BINANCE_TESTNET=false` для `api-live`
- **Симптом:** Живые боты запускались, но сразу падали при попытке подключения к Binance.
- **Причина:** В `docker-compose.yml` для `api-live` не было переменной `BINANCE_TESTNET`. Без неё бот не мог подключиться к live API Binance и выходил с ошибкой.
- **Исправление:** Добавлена переменная `- BINANCE_TESTNET=false` в секцию `environment` сервиса `api-live`.

#### 18.17.5 `botPaths.ts` — временное изменение `configPath` (отменено)
- Во время отладки `configPath` временно возвращал относительный путь `path.join("configs", BOT_ENV, configFileName(symbol))`. Возвращено к absolue путю через `BOT_CONFIG_DIR`, так как иначе reconcile-цикл не находил процессы ботов.

### Как запустить после деплоя

```bash
# SSH-туннель (в отдельном окне PowerShell)
ssh oracle-bot

# В браузере: http://localhost:5176 — Arm, затем Start у нужного бота

# Или все боты разом через CLI:
ssh oracle-bot "cd /opt/trading-bot && bash /tmp/start_all_bots.sh"

# Проверить статус:
ssh oracle-bot "cd /opt/trading-bot && docker compose ps api-live"
ssh oracle-bot "cd /opt/trading-bot && curl -s http://localhost:5001/api/bots | tr ',' '\n' | grep -E 'is_running' | sort | uniq -c"
```

### 2026-10-23 (реверс-цепочка без преждевременного закрытия, jitter против банов, SYNC_RUNTIME)

#### 23.1 `bot/main.py` — реверс-цепочка продолжается при отрицательном суммарном PnL
- **Проблема:** при закрытии обратной ноги по TP1 цепочка завершалась даже если суммарный PnL цикла всё ещё отрицательный. Продолжение цепочки (открытие следующей ноги) срабатывало только при ударе по SL (`main.py:1916`). TP1 на обратной ноге с минусом приводил к закрытию цикла в убыток вместо перехода на следующую ногу.
- **Исправление:** после `apply_hit_async("TP1")` для `is_reverse` позиции, если `pnl < 0` и `chain_step < chain_max`, бот открывает следующую ногу реверса (풀 copy логики `open_reverse_position` с `NET_REALIZED`, `net_position`, `unrealized`, `cycle_loss_cap` и backstop). Цепочка продолжается до тех пор, пока суммарный PnL не станет положительным или не достигнет `reverse_chain_max`.
- **Дефолт `reverse_chain_max`:** `2 → 10` (`main.py:1923`), соответствует `config.py:99`. LTC имеет `reverse_chain_max: 100` в своём конфиге.

#### 23.2 `bot/config.py` — `reverse_cum_loss_pct` выключен
- `reverse_cum_loss_pct: 10.0 → 0.0` — кросс-кап убытка в 10% от депозита больше не прерывает reverse-цепочку раньше времени. Лимитом теперь является только `reverse_chain_max`.

#### 23.3 `bot/position_tracker.py` — фикс двойного подсчёта `orig_leg_pnl`
- При закрытии reverse-позиции с биржевыми данными (`exchange is not None`) `total_trade_pnl` уже включает обе ноги цикла (из `_exchange_cycle_summary`). Раньше к нему прибавлялся `orig_leg_pnl` — убыток первой ноги считался дважды, итоговый PnL занижался. Теперь `orig_leg_pnl` прибавляется только при fallback на локальный расчёт (`exchange is None`).

#### 23.4 `bot/main.py` — jitter 0–60 с в `on_candle` против банов Binance -1003
- Все 40 ботов теперь засыпают на случайное время после закрытия свечи перед обработкой `on_candle`. Это убирает синхронный всплеск REST-запросов klines в :00/:05/:10, который приводил к IP-бану Binance (код -1003, «banned until <ms>»). Баны прекратились.

#### 23.5 `bot/main.py` — `SYNC_RUNTIME` в `periodic_position_check`
- Если трекер пуст, но на бирже есть позиция (открыта вручную, предыдущим экземпляром бота или до перезапуска), бот подхватывает её в состояние: создаёт `Position` с направлением, entry, SL/TP из конфига, `reverse_chain_step=0`. Позиция появляется в дашборде и начинает торговаться нормально. Проверка работает раз в час в `periodic_position_check`.

#### 23.6 `bot/recovery_config.yaml` / `.env.live` — `max_positions: 1`
- Глобальный лимит открытых позиций — 1. Пока открыта хотя бы одна позиция (LTC или DOGE), новые входы для остальных монет блокируются сервером с причиной `max_positions positions=N`. Reverse-ноги к уже открытой позиции слот не ocupают.

#### 23.7 Тесты и деплой
- `cd bot && python -m pytest tests/` — `128 passed`, 0 упавших.
- Контейнер `replit_scalper-api-testnet` перезапущен, 39 ботов работают с новым кодом.
- Изменения скопированы на сервер в `/opt/trading-bot/bot/` (main.py, config.py, configs/testnet/config_ltc.yaml, recovery_config.yaml).

### 2026-10-26 (пыль ниже MIN_NOTIONAL: Decimal-округление, log-only close_dust, reverse_chain_max=10)

Волна ошибок `-2022 ReduceOnly Order is rejected` на testnet. Корень — неверное округление
quantity и попытки закрыть остаток, который биржа закрывать не даёт. Три коммита, все задеплоены
на `main` в тот же день.

#### 26.1 `bot/order_manager.py` — `_round_step()`/`_adjust_price()` на Decimal (`9729fcb`)
- Было `math.floor(value / step) * step`: для `qty=73.1, step=0.1` деление даёт `730.9999999999999`,
  floor → `730`, результат `73.0` — на шаг **меньше** позиции. Частичное закрытие (TP1/reduceOnly)
  закрывало 73.0 из 73.1 и оставляло на бирже 0.1. Следующий TP/SL на этот остаток биржа отклоняла
  с `-2022`.
- Стало: `Decimal(str(value)) / Decimal(str(step))` с `ROUND_FLOOR`. `73.1 / 0.1 = 731` ровно.
  Тот же путь для цен в `_adjust_price()` (шаг/тик из `PRICE_FILTER`).
- Регресс: `test_round_step.py` и `test_round_step_random.py` — 200 000 точных кратных значений
  без единого расхождения и 50 000 случайных диапазонов без нарушений шага.

#### 26.2 `bot/order_manager.py` — `_is_dust_notional()` и защита в `open_position`
- Новый хелпер: `qty * price < MIN_NOTIONAL * 0.98` (запас на округление цены) и только для `mode=live`.
- `open_position` не выставляет TP/SL, если позиция пылевая; reverse-нога не открывается, если
  противоположная нога была бы пылью (`last_reverse_skip_reason="dust"`).

#### 26.3 `bot/order_manager.py` — `close_dust()` стал log-only (`40fc807`)
- Проверено на testnet: пыль нельзя закрыть ничем — `MARKET reduceOnly` → `-2022`,
  обычный `MARKET` → `-4164`, а `STOP_MARKET closePosition=true` принимается, но для остатка 0.1
  биржа записала `quantity=80.8` и при триггере продала 80.8, открыв встречную позицию на ~$81
  (DOTUSDT, 26.10.2026 06:28; guard закрыл её через минуту с +$0.048).
- Теперь **никаких ордеров**: WARNING `[DUST] Residual below minNotional cannot be closed with an
  order ...` не чаще раза в 30 минут и возврат `False`. Остаток игнорируется; в one-way режиме
  следующий вход неттится с ним.
- Регресс: `test_close_dust.py` — dust 0.1 и 4.87, нормальная позиция 5.0, троттлинг лога и флэт:
  ни одного вызова `futures_create_order`.

#### 26.4 `bot/main.py` — guard'ы против пыли
- `_sync_position_on_start`: пыль на бирже не восстанавливается как позиция, висящие ордера снимаются.
- Pre-entry guard: «застрявшая» пыль в трекере больше не блокирует новый вход.
- Retry-цикл reverse: при `last_reverse_skip_reason == "dust"` попытки прекращаются (иначе бот
  крутил бы реверс по кругу).

#### 26.5 `bot/configs/testnet/config_ltc.yaml` — `reverse_chain_max: 100 → 10` (`867d95c`)
- У остальных 39 ботов уже было 10. После правки у всех 40 `reverse_chain_max = 10`.
- Дефолт в `config.py` — тоже 10; в README §3.6c таблица приведена в соответствие.

#### 26.6 Деплой и состояние (2026-10-26, UTC)
- `9729fcb` — 06:25:09, `40fc807` — 06:35:47, `867d95c` — 06:43:57. Деплой: `git fetch origin main`
  → `git reset --hard FETCH_HEAD` → `docker compose restart api-testnet`.
- После деплоя: testnet 40/40 запущено, heartbeats свежие, реальных ошибок (`-2022`/`-4164`/Traceback)
  0, позиций — одна `UNIUSDT`; live 0/40, позиций нет, контейнер `api-live` не трогали.
- При рестарте часть ботов пишет `Another bot instance already running` (гонка lock-файла);
  API переспавнивает их, на выходе 40 уникальных процессов.
- Остаток к сверке: `UNIUSDT` — трекер 5.0, биржа 4.0 (след ручной диагностики `reduceOnly` 1.0) —
  закрыт правкой 26.7 (объём state подгоняется под биржу при старте).
- README дополнен разделом §3.2a (пыль, MIN_NOTIONAL, Decimal-округление).

#### 26.7 `bot/main.py` — сверка объёма state с биржей и guard на сбой опроса
- **`_adopt_exchange_qty()`**: допуск `_qty_tol` равен одному шагу лота, а шаг бывает крупным —
  у `UNIUSDT` `stepSize=1`. Поэтому state `remaining_qty=5.0` при биржевых `4.0` проходил сверку
  `_state_matches_exchange` как совпадение, и бот продолжал считать позицию пятёркой. После ручного
  `reduceOnly` 1.0 это давало `[SYNC] TP limit already present ... qty=5.0 orderQty=4.0` и риск
  `-2022` на последующих закрытиях. Теперь при старте state выравнивается по фактическому объёму
  (`[SYNC] Qty desync ... adopting exchange qty`); при `tp1_hit=True` `total_qty` только
  увеличивается, чтобы сохранить `total >= remaining`.
- **Сбой опроса `-1`**: `_get_real_position_qty()` возвращает `-1.0`, если запрос позиций не удался.
  В `_sync_position_on_start` это уходило в ветку «позиции нет»: state и `botsl_*` backstop
  снимались, а открытая сделка в БД закрывалась по выдуманному PnL. Теперь `-1` логируется как
  `[SYNC] Position poll failed — keeping saved state untouched`, стейт не меняется.
- Регресс: `test_adopt_qty.py` — 5→4, совпадение, `tp1_hit` с сохранением `total`, `-1` и `pos=None`;
  все 6 без ордеров и записи на биржу.

#### 26.8 `docker-compose.yml`, `bot/binance_gate.py` — включён общий шлюз rate-limit
- **Причина.** Проверка банов за сутки: 3 эпизода `-1003` (25.10 10:45 ARB+SUI, 11:00 MTL,
  20:30 FIL+TAO), у testnet-сообщений нет `banned until`, поэтому бот ждал только джиттер 1–3 с.
  При этом `X-MBX-USED-WEIGHT-1M` в логах доходил до **900–3500** при лимите 2400
  (позже выяснилось, что на testnet этот заголовок недостоверен — см. 26.9).
- **Регрессия конфига.** Шлюз был включён для `api-testnet` ещё 17.10 (changelog 2026-10-17), но при
  синхронизации compose с Oracle-рантаймом (`0e23cea`) переменные `BINANCE_GATE_*` потерялись —
  в логах каждого бота было `[RATE_LIMIT] Gate OFF (BINANCE_GATE_ENABLED!=1)`.
- **`docker-compose.yml` → `api-testnet`**: `BINANCE_GATE_ENABLED=1`, `BINANCE_WEIGHT_LIMIT_1M=2400`,
  `BINANCE_SHED_AT=0.75`, `BINANCE_BAN_FALLBACK_SEC=30`. `api-live` не менялся (по умолчанию выключен).
- **`binance_gate.py`: общая пауза на бан без таймстампа.** Раньше `-1003` без `banned until` и без
  `Retry-After` не записывался в общий файл: один бот ждал 1–3 с, а остальные 39 продолжали слать
  запросы и продлевали IP-бан. Теперь такой `-1003` пишет `ban_until_ms = now + BAN_FALLBACK_SEC`
  (30 с), и все боты видят паузу через общий файл; критичные запросы тоже ждут — во время бана они
  всё равно не пройдут.
- Регресс: `test_wrap_client_shares_ban_without_timestamp` в `bot/tests/test_binance_gate.py`;
  весь набор gate-тестов — 36 passed.

#### 26.9 `bot/binance_gate.py` — диагностика спроса и проверка достоверности веса на testnet
- **Зачем.** После включения gate shedding срабатывал десятки тысяч раз, но `X-MBX-USED-WEIGHT-1M` всё
  равно показывал пики 2600–3100 — нужно было понять, кто реально ест лимит.
- **`note_request()` + строка `demand`.** Шлюз считает запросы по эндпоинтам (метод + путь без query),
  суммирует запрошенный вес, shed и критичность и раз в 60 с пишет:
  `[RATE_LIMIT] demand 60s | req=164 w=383 critical=164 shed=0 | GET /fapi/v1/positionRisk req=225 ...`
  (топ-6 по весу). Счётчики сбрасываются после каждой строки.
- **`_estimate_weight` для klines.** Вес теперь по `limit` (1 / 2 / 5 / 10), а не всегда 1 — иначе прогрев
  на 300–500 свечей недооценивался. `limit` ищется в kwargs, затем в `data`/`params`, затем в URI.
- **Результат замеров: заголовок веса на testnet недостоверен.**
  - Реальная нагрузка фермы по `demand`: **~400 weight/мин на 40 ботов** (positionRisk 5 × 6–7/мин у бота
    с открытой позицией, klines limit=2 на закрытии свечи, leverage/exchangeInfo при старте) — в 6 раз
    ниже лимита 2400.
  - Пять одинаковых `positionRisk(UNIUSDT)` подряд дали `w=57, 68, 11, 7, 82` — значение скачет и
    убывает внутри одной минуты.
  - На production тем же клиентом заголовок чистый: `time()` +1, `markPrice` +1, `klines limit=2` +1,
    `limit=300` +2.
  - Вывод: testnet отдаёт счётчик от разных бэкендов/общий на всех, поэтому «900–3500 при лимите 2400» —
    шум тестнета, а не перегрузка с нашей стороны. Shedding по такому сигналу — мягкий тормоз, не более;
    основная польза gate — общая пауза при `-1003`.
- Регресс: `test_note_request_aggregates_and_logs` и проверки веса klines в `test_estimate_weight_account`;
  gate-тесты — 37 passed.

### 2026-10-27 (TP reverse-цепи под фактический объём, «протухание» позиций)

- **Симптом.** `UNIUSDT`: цепочка планировала нетто ~15, но из-за потолка нотионала/ручного `reduceOnly`
  на бирже осталось `LONG 4.0 @ 6.948`, а TP остался от планового объёма — `7.225` (+4% от триггера).
  На этом TP цикл закрывался с убытком **≈ −2.4 USDT** по реализованному net `−3.70`, хотя лимит
  cumulative loss cap — 5% депозита (≈ 5.22 USDT при equity ~104). То есть позиция закрывалась бы
  в минус раньше разрешённого порога.
- **`_reverse_cycle_tp_price()`** — целевой TP цикла под фактический нетто:
  `nr + s*q*(T−A) − (fee+profit)*q*T = 0`, где `nr` — реализованный net закрытых ног, `q` — живой
  объём, `A` — фактический вход, `s=+1` (LONG) / `−1` (SHORT). Для UNI (`q=4`, `A=6.948`,
  `nr=−3.700102`, taker 0.05%, profit 0.1%) TP = **7.885** вместо 7.225; на нём цикл выходит
  в +0.1% notional, а не в минус. SHORT-знаменатель `q*(1+fee+profit)` — асимметрия учтена.
- **`_recalc_reverse_cycle_tp()`** — снимает старый reduceOnly LIMIT (backstop STOP_MARKET/algo
  не трогается), ставит новый TP на фактический объём, обновляет `tp1_price/tp2_price/exchange_tp_price`
  и state. Вызывается (а) на старте после `_adopt_exchange_qty`, (б) на тиках для reverse-позиций
  не чаще `REVERSE_TP_RECALC_INTERVAL_SEC` (300 с). При ошибке постановки возвращает прежний TP.
  Startup теперь также пишет живой объём в строку БД (`update_open_trade`) — в дашборде больше нет
  `qty=5.0` при биржевых 4.0.
- **«Протухание» позиции (`MAX_POSITIONS_IGNORE_AFTER_HOURS`).** В общем `bot/recovery_config.yaml`
  по-прежнему `0` (выкл — так лимит `max_positions` строгий, см. 2026-10-08). Добавлен ENV-оверрайд
  в `readConfig()` (`routes/trading.ts`), в `docker-compose.yml` у `api-testnet` —
  `MAX_POSITIONS_IGNORE_AFTER_HOURS=2`. Позиция старше 2 ч не занимает слот `max_positions`,
  но сама не закрывается — слот освобождается для нового сигнала. `api-live` остаётся 0.
  Невалидное значение (`NaN`, `<0`) игнорируется и берётся yaml.
- **Побочный эффект «протухания» и его фикс (`routes/trading.ts`, фикс (б)).** «Просроченная» позиция
  выпадает из `occupied`, поэтому перестаёт опознаваться как `own_slot` по БД. Если слот занял свежий
  символ, следующая reverse-нога упиралась в `max_positions`, хотя позиция на бирже есть. Теперь при
  заблокированном информационном запросе (`reserve=false`, т.е. reverse-добор) `/trading/check`
  спрашивает биржу (`positionRisk?symbol=`, кэш 5 с на символ) и при живой позиции отвечает
  `allowed:true, own_slot:true`. Настоящие новые входы (`reserve=true`) проверяются строго, без поблажек;
  при `MAX_POSITIONS_EXCHANGE_CHECK=1` точечный запрос не нужен (символ и так в occupied).
- **Cap после неудавшегося SL (`bot/main.py`, фикс (а)).** Тиковая проверка cap выполнялась только при
  `not hit`, поэтому «залипший» `hit == "SL"` (реверс-нога не открылась) навсегда скрывал cap: цикл уезжал
  до биржевого backstop. Добавлен `_cap_after_unclosed_sl()`: если после SL-хита позиция осталась открытой
  и она reverse — проверка cap добирается тем же тиком, закрытие идёт через `process_hit("CUM_LOSS_CAP")`
  (троттлинг и защита от двойного закрытия — внутри `_CUM_CAP`).
- **Протухшая цепочка закрывается в минимальный плюс, не дожидаясь TP (`bot/main.py`).** «Протухание»
  освобождало слот, но старые цепочки копились: 27.10 в 13:40 на бирже было 4 живых цепочки (UNI step 5,
  FET step 3, POL step 3, AVAX step 1) при `max_positions=1`, т.к. три из них старше 2 ч не считались.
  Теперь `_expired_cycle_profit_snapshot()` на тиках (троттлинг `EXPIRED_CLOSE_INTERVAL_SEC=10`) для
  reverse-позиции старше `MAX_POSITIONS_IGNORE_AFTER_HOURS` считает net цикла (реализованный net закрытых
  ног + плавающий) и, если он покрывает **комиссию выхода рынком + добавку к безубытку**,
  закрывает весь цикл рынком через `process_hit("EXPIRED_PROFIT")` → `_close_cycle_by_cum_loss_cap("expired_profit")`.
  Добавка масштабируется по размеру текущей ноги (вариант B): `clamp(0.5% × leg_notional, $0.04, $0.10)`
  (`EXPIRED_MIN_PROFIT_BPS=50`, `EXPIRED_MIN_PROFIT_MIN_USD=0.04`, `EXPIRED_MIN_PROFIT_MAX_USD=0.10`
  в `.env.live`), т.е. до $8 нотионала — пол $0.04 (не ниже прежнего компромисса), $8–$20 — 0.5 %,
  от $20 — cap $0.10. При `BPS=0` используется
  фиксированный `EXPIRED_CLOSE_MIN_PROFIT_USD` (0.02 в testnet, 0.04 в live как fallback).
  Метки: `exit_reason=REVERSE_EXPIRED_PROFIT`, `cycle_close_reason=expired_profit`. TP/SL снимаются,
  остаток добивается, строка финализируется по полному окну цикла. Возраст считается от первого филла
  цикла (как и в слот-лимите), поэтому «протухшая» цепочка не ждёт своего TP бесконечно; в минусе она
  по-прежнему ждёт (закрытие только в плюс) либо срабатывает cum-loss cap.
- **Cumulative loss cap проверен** (не менялся): `REVERSE_CUM_LOSS_PCT=5`, `REVERSE_CUM_REF_DEPOSIT_USD=0`
  → порог = 5% от equity цикла (~5.22 USDT). Проверка идёт на каждом тике и на свече, закрытие —
  market reduceOnly + финализация `REVERSE_CUM_LOSS_CAP`. Текущий цикл UNI: realized −3.70,
  unrealized +0.45 → до порога ~2 USDT запаса; закрытия в минус ниже порога больше не будет,
  т.к. TP пересчитан на безубыток+профит.
- **`-2022 ReduceOnly` от биржи: TP и закрытие переходят на `closePosition` (`bot/order_manager.py`).**
  27.10 AVAXUSDT: позиция `SHORT 4` жива, открытых ордеров ноль, но биржа отдавала `bidNotional=77.2`
  («фантомные» объёмы после отмены/переворота) и отклоняла **любой** `reduceOnly` с -2022 — и TP-лимит,
  и закрытие рынком. Итог: цепочка без TP, а cum-loss cap и новое правило «протухшей» цепочки физически
  не могли её закрыть (закрытие шло `MARKET reduceOnly`). Теперь:
  * `_place_tp_limit` при -2022 (и живой позиции) ставит `TAKE_PROFIT_MARKET` + `closePosition=true`
    по той же цене (`workingType=MARK_PRICE`) — выход рынком по триггеру, цена хуже лимита только на
    проскальзывание; `-2021` («сработал бы сразу») не ошибка: позиция уже на целевом уровне;
    для частичного TP (TP1 < 100%) fallback запрещён (закрыл бы всю позицию) — остаётся backstop;
  * `close_position_market` при -2022 перечитывает объём и закрывает обычным `MARKET` без `reduceOnly`,
    после чего проверяет, что не перевернул позицию, и добивает случайную встречную ногу;
  * SYNC (`_ensure_exchange_protection`) и пересчёт TP (`_recalc_reverse_cycle_tp`) ищут/снимают условный
    TP в algo-книге (`futures_get_open_algo_orders`), иначе на каждом старте появлялся бы дубликат цели;
  * биржа держит только один `closePosition`-ордер на направление (-4130): перед постановкой стопа
    `_cancel_close_position_orders()` снимает все такие ордера по стороне (включая «осиротевший» стоп
    от прошлого запуска и условный TP), затем ставит свой; `_place_tp_limit` не ставит условный TP,
    если `closePosition`-стоп уже висит (выход по TP отработает виртуальный триггер + рынок).
- **Регресс:** новые `bot/tests/test_reverse_tp_recalc.py` (формула LONG/SHORT, инвариант «PnL цикла
  = целевой профит», пересчёт со снятием старого лимита, идемпотентность, пропуск не-reverse),
  `bot/tests/test_cap_after_unclosed_sl.py` (cap только после `SL`, только для reverse-позиции,
  no-op при выключенном cap, ошибка проверки не ломает тик),
  `bot/tests/test_expired_profit_close.py` (молодой цикл не трогаем, плюс меньше комиссии выхода — ждём,
  порог с минимальным профитом, выключено при 0 ч, throttle, нет entry_time) и
  `bot/tests/test_reduce_only_fallback.py` (TP → `closePosition`, частичный TP / нет позиции / уже стоит
  стоп — без fallback, чужие коды ошибок пробрасываются, закрытие обычным `MARKET` + ремонт переворота,
  SYNC видит условный TP, пересчёт снимает его из algo-книги, осиротевший closePosition-стоп снимается
  перед постановкой нового, -4130 без запаса → None); весь набор
  `cd bot && python -m pytest tests -q` — **170 passed**.

---

## 19. Сверка PnL, единый баланс и рабочее окружение (17–19.11.2026)

Раздел фиксирует то, что появилось после §18: сверка закрытых сделок с биржей, юнит-тесты,
один источник баланса в API и настройка работы с телефона. Даты — Europe/Kyiv.

### 19.1 Зачем сверять PnL с биржей
Бот считает PnL локально (трекер + `OrderManager.get_realized_pnl()`), и при закрытии «извне»
(SIGTERM, `close_all`, ветка «reverse не открыт», срабатывание биржевого стопа) fallback может вернуть
`-entry_commission` — в БД вместо долларов оказывается `-$0.02`. Такие строки незаметно искажают
статистику и дневной лимит. Источник истины — `futures_account_trades` (`userTrades`) Binance.

### 19.2 Как работает `bot/reconcile_pnl.py`
- Модель БД: одна строка `trades` = один цикл (исходная нога + реверсы), `pnl`/`cycle_pnl` — итог цикла.
- `_align_flat()` отрезает ведущие «закрывающие» филлы прошлого цикла (`realizedPnl ≠ 0` при позиции 0).
- `_round_trips()` собирает round-trip'ы «позиция 0 → … → 0»; флип закрывает текущий и открывает новый.
  `|pos| <= 1e-9` считается нулём (почему — §19.4).
- `net = Σ realizedPnl + Σ commission + funding` за цикл (комиссия в `userTrades` положительная — вычитается).
- Строка патчится только при однозначной привязке: последний trip в ±180 с от `exit_time`,
  `len(trips) == chain_depth`, направление совпадает. Для одиночной ноги — fallback по `entry/exit` ±15 мин
  и цене входа ±0,5 %.
- Запись: `UPDATE … WHERE id=? AND ROUND(pnl,4)=?` — если строку успел изменить бот, запись пропускается.
- Обновляются `pnl`, `commission` и (если совпадал) `cycle_pnl`. Допуск на расхождение — $0.01.
- Окно чтения филлов — от закрытия предыдущего цикла; ≥1000 филлов на символ → skip (история обрезана).

### 19.3 Запуск и cron
```bash
# из контейнера api-live (там есть binance и .env.live)
docker exec replit_scalper-api-live python3 /app/bot/reconcile_pnl.py --hours 48           # dry-run
docker exec replit_scalper-api-live python3 /app/bot/reconcile_pnl.py --hours 48 --apply   # запись

# один символ / свой допуск
docker exec replit_scalper-api-live python3 /app/bot/reconcile_pnl.py \
  --hours 168 --symbol ATOMUSDT --drift-sec 180
```
По умолчанию — **dry-run** (в БД ничего не пишет). Лог: `data/pnl_reconcile.log`.

Cron пользователя `ubuntu` (каждый час):
```
17 * * * * /usr/bin/sudo -n docker exec replit_scalper-api-live python3 /app/bot/reconcile_pnl.py --hours 48 --apply --limit 20 >> /opt/trading-bot/data/cron_pnl_reconcile.log 2>&1
```
Вывод cron дополнительно пишется в `data/cron_pnl_reconcile.log`.

### 19.4 Результат и разобранный кейс `#48714 ATOMUSDT`
Текущий прогон: `checked=42 mismatched=0 updated=0 no_trip=0 errors=0` — расхождений нет.

До фикса каждый час висела одна строка:
`#48714 ATOMUSDT skip: привязка к round-trip'у неоднозначна (граница цикла не собрана)`.
Причина оказалась не в данных, а в float: `-3.84 + 3.84 = 6.7e-16`. Условие переворота
`pos < 0 < new_pos` считало это переворотом → появлялась фантомная нога `LONG 15:42:03..15:50:03`
с `rp=0` → `len(cycle)=3` при `chain_depth=2` → skip. Фикс: нормализация `|pos| <= QTY_EPS (1e-9)`
в `_round_trips()` и `_align_flat()`. PnL строки при этом не изменился (`net = 0.014184` совпал с БД).

### 19.5 Тесты
```bash
cd /opt/trading-bot
python3 -m unittest discover -s tests -t . -v     # 12 тестов
```
- `tests/test_reconcile_pnl.py` — `_parse_ms`, `_round_trips`, `_align_flat`: простая нога, частичное
  закрытие, флип, регресс float-остатка (`#48714`), комиссия в не-USDT, хвост прошлого цикла.
- Только stdlib `unittest`: pytest на сервере не установлен. Тесты запускаются **на хосте** — каталог
  `tests/` не смонтирован в контейнер (проброшены `bot/`, `data/`, `lib/`, `logs/`,
  `artifacts/api-server/src/`).
- `bot/tests/` (170 тестов) по-прежнему запускаются через pytest: `cd bot && python -m pytest tests -q`.

### 19.6 Один источник баланса
`lib/account-balance.ts` → `getLiveAccount()`: `wallet`/`upnl`/`equity` из `/fapi/v2/account`,
кэш 5 с, 3 попытки, fail-safe (последний успешный снимок, иначе `DEPOSIT_USD`).

| эндпоинт | поля | источник |
|---|---|---|
| `GET /api/trading/status` | `wallet_balance_usd`, `equity_usd`, `upnl_usd` | `getLiveAccount()` |
| `GET /api/live/drawdown` | `wallet`, `equity`, `reference` | `getLiveAccount()` |
| `GET /api/live/daily-loss` | `wallet_balance_usd` | `getLiveAccount()` |

Во всех трёх есть `wallet_source` (`binance:totalWalletBalance` или `daily_baseline`).
До 19.11 `/status` отдавал `daily.baseline` (баланс на 00:00 по Киеву), из-за чего в UI было два разных
«баланса» на одном счёте: 9.3024 и 9.4931. База дня осталась отдельным полем
(`daily_baseline_usd` / `baseline`) и продолжает задавать дневной лимит.

### 19.7 Дневной лимит и глобальные лимиты
- Расчёт — `lib/dailyRisk.ts`: `net(день) = Σ pnl закрытых сегодня + unrealized`, граница дня —
  **Europe/Kyiv** (не UTC).
- База — `data/daily_baseline_<env>.json`: фиксируется один раз в начале дня как `wallet − realized`.
- Лимит — `база × total_loss_pct / 100` (live: 10 %); при `net <= -лимит` — stop + flatten.
- **Переводы средств** (`TRANSFER` / `INTERNAL_TRANSFER` из `/fapi/v1/income`) с момента фиксации базы
  добавляются к базе (`transfers_usd`): депозит увеличивает капитал дня и лимит, но **не** считается
  прибылью в `net`. Кэш 60 с. Подробнее — §19.13.
- `data/global_limits_<env>.json` (правится из дашборда, применяется без рестарта):
  live — `max_positions: 30`, `max_positions_with_expired: 70`, `max_position_loss_pct: 30`
  (30 % — осознанное решение владельца).
- Убыток позиции ограничен **одним** глобальным `max_position_loss_pct`; per-bot `position_loss_pct`
  и env `LIVE_MAX_DRAWDOWN_PCT` не используются, `checkMaxDrawdown()` в `live.ts` — no-op.
- «Протухшие» цепочки: `EXPIRED_HARD_CLOSE_HOURS=0` (по возрасту не закрываются) и закрытие только когда
  net ≥ комиссия выхода + добавка `clamp(0.5% × leg_notional, $0.04, $0.10)` (live). В testnet
  масштабирование выключено, добавка фиксированная `EXPIRED_CLOSE_MIN_PROFIT_USD=$0.02`.
- **Старт флота при 60+ ботах:** `POST /api/bots/start-staggered` с телом
  `{"batchSize":10,"delayMs":25000}` запускает остановленных ботов батчами — иначе одновременно
  стартующие боты давали всплеск ~1500/2400 weight и срабатывал собственный shed-гейт.
- **Общий rate-limit гейт live:** `BINANCE_GATE_ENABLED=1`, `BINANCE_WEIGHT_LIMIT_1M=2400`,
  `BINANCE_SHED_AT=0.35` (сброс второстепенных запросов уже при 840/2400: при 60 ботах фон ~1000,
  поэтому прежние 0.5 срабатывали уже после пика).
- **Разброс обновлений realized-net:** `CUM_CAP_REALIZED_TTL_SEC=60`, `CUM_CAP_REALIZED_TTL_JITTER=0.4`
  — TTL кэша реализованного net цикла ±40 % по символу (crc32). Без разброса 60 ботов с одинаковым
  TTL дёргали `userTrades` (вес 20) синхронно: залп ~1200 weight за 14 с поверх фона ~1000 → часовой
  IP-бан в ~:17. Тот же паттерн, что `_reverse_tp_recalc_interval_for`.
- **Отложенный SL при бане:** если reverse-нога не открылась из-за `-1003/-429`
  (`order_manager.last_reverse_skip_reason="rate_limit"`), первая нога НЕ закрывается по SL сразу:
  `main._defer_reverse_sl_for_rate_limit` откладывает решение (`DEFERRED_REVERSE_SL_MAX_SEC=180`,
  ретрай `DEFERRED_REVERSE_SL_RETRY_SEC=5`), тик-цикл не блокируется, биржевой backstop остаётся live.
  Раньше ретраи 3×2 с проваливались в бан и нога закрывалась по SL (ETHFI/KAS/PUMP, −$0.264).
  Тест: `bot/tests/test_deferred_reverse_sl.py`.
- **Мониторинг бана** (`artifacts/api-server/src/lib/banMonitor.ts`): раз в 15 с читает общий
  `ban_until_ms`, одно уведомление на каждый новый бан в Telegram (`TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_CHAT_ID` из env, иначе chat_id берётся из `clients.telegram_chat_id`). Без токена событие
  пишется в `data/binance_ban_events_<env>.log`; дедупликация — `data/binance_ban_notified_<env>.json`.

### 19.8.1 Maintenance 23.11.26: баны и выравнивание позиций
**Что изменено (коммиты `2b2f972` → `7e011b3` → `b895659`):**

1. **`b895659` — пол добавки к безубытку `EXPIRED_MIN_PROFIT_MIN_USD` 0.025 → 0.04**
   (`EXPIRED_MIN_PROFIT_BPS=50`, `EXPIRED_MIN_PROFIT_MAX_USD=0.10`). Live приводится только после рестарта;
   ниже плашка — фиксированная добавка.
2. **`7e011b3` — ban-aware reverse в `bot/main.py` + `bot/order_manager.py`:**
   - если reverse-нога не открылась из-за `-1003/-429` (`last_reverse_skip_reason="rate_limit"`,
     помечается в `open_reverse_position`), первая нога НЕ закрывается по SL сразу
     (`main._defer_reverse_sl_for_rate_limit`): решение откладывается до снятия бана + `DEFERRED_REVERSE_SL_RETRY_SEC` (5 с),
     бюджет `DEFERRED_REVERSE_SL_MAX_SEC=180`, повтор идёт через `_due_deferred_reverse_sl` в тик-цикле
     (тик не блокируется). Раньше ретраи 3×2 с гарантированно проваливались в бан и позиция закрывалась
     по SL (ETHFI/KAS/PUMP, −$0.264).
   - причина сбрасывается до ветвления reverse (`order_mgr.last_reverse_skip_reason = None`) — чтобы stale
     `rate_limit` не отложил SL, где reverse не пытались открыть.
3. **TTL кэша realized-net с разбросом:** `CUM_CAP_REALIZED_TTL_SEC=60` +
   `CUM_CAP_REALIZED_TTL_JITTER=0.4` — TTL ±40 % по символу (crc32, стабилен между процессами),
   в `bot/cum_loss_cap.py::_realized_ttl_for` вместо фиксированного `realized_ttl_sec=30`.
4. **`BINANCE_SHED_AT` 0.5 → 0.35** (live) — блокируем сброс секундарных запросов при 840/2400
   (при 60 ботах фон ~1000; вчера сам шед срабатывал уже после пика).
5. **`bot/diag_cycles.py`** — cap читается из `global_limits_<env>.json` (реально 30),
   а не из env-fallback 5 (выводило в заблуждение).
6. **Данные (БД):** переоткрыты строки 61369 (XLMUSDT, SHORT 45) и 62552 (INJUSDT, LONG 0.8) —
   в БД отсутствовали, хотя на бирже есть (сверка 54/54 после исправления).

**Фактический ход (сейчас ~06:58 UTC):** рестарт 22:21 UTC вчера, `start-staggered` — started=60, failed=0,
60 процессов, 0 дублей по символам; env живых ботов проверен через `/proc/*/environ` —
`MIN=0.04 SHED=0.35 TTL=60 JITTER=0.4 DEFER=180`; бана нет, вес фон ~900–1200/2400.

### 19.8.2 Планы и чекпоинты (для проверки через БД/логи)

| Время (Kyiv) | Что проверяем | Где берём |
|---|---|---|
| **24.11 ~22:26 — CP1 (+24 ч)** | Медиана/мин/средние expired-закрытий, $/ч, очередь >2ч/>6ч/>24ч, отсутствие cap/deadline, мин pnl новых expired | `data/bot_live.db`, `curl 127.0.0.1:5001/api/trading/status` |
| **25.11 ~22:26 — CP2 (+48 ч)** | Основной вывод по тем же критериям (сравнение с периодом до рестарта + сутки, когда ты спал) | то же |
| **26.11 ~22:26 — CP3 (+72 ч)** | Финальное подтверждение; если что-то вырастает (очередь/негативные expired) — отдельный действия без рестарта (настройка env через API) | то же |

Мониторинг банов до чекпоинтов: сэмплер веса `/tmp/opencode/gate_sample_24.log` (окно ~07:17 UTC),
`data/binance_ban_events_live.log`. Критерий исправления банов: пиковый вес в часах ~:17 созревает,
а вес в окнах бана не повторяется выше ~2400 постоянно; если после первого пика вес снижается к ~1000 стабильно — считаем исправление успешным.

### 19.8 Работа с телефона (OpenCode на VPS)
ПК может быть выключен: сервер OpenCode живёт на VPS.
- бинарь `~/.opencode/bin/opencode`, сервис слушает `127.0.0.1:49374`;
- systemd user unit `opencode.service` + `loginctl enable-linger ubuntu`;
- наружу — через OpenTunnel (`remote=true`), адрес переживает рестарт сервиса;
- пароль: `~/.opencode/bin/opencode service get password` (в репозиторий и README не кладём);
- проект — `/opt/trading-bot`, сессия «Скальнер 3»;
- проверка «я на VPS»: `hostname` → `trading-bot`, `whoami` → `ubuntu`.

### 19.8.3 Суточный анализ 23.11→24.11 (с рестарта 22.11 22:24 UTC)

- **Закрыто:** 165, pnl **+14.22**, отрицательные: 2 (min −1.4654 = CYBERUSDT 22.11).
- **Expired:** 24, sum **+1.95**, avg **+0.080/ч**; min +0.0407, max +0.1293.
- **Очередь:** 54 открыто (>2 ч — 53, >6 ч — 41, >24 ч — 19). Свободно 16 слотов до 70.
- **Баны:** 22 события (пиковый вес 2399–2400/2400 в окне :17 UTC, ~1 бан/ч, фаза ~:17 UTC). Текущий вес ~328/2400.
- **daily_net (API):** +15.42; wallet 52.63.
- Влияние: первый день флота после рестарта — net положительный, expired-рейт 1.09/ч в рамках нормы; к завтрашнему CP2 добавится полный период.

### 19.8.4 Итоги — часовой всплеск веса (сэмплер, 09:05–09:23 UTC)

- **Пик:** `used` 886 → 1052 (09:17:15) → **2329 (09:17:37)** → **2400 (09:17:47–09:17:55)**, 35 сэмплов > 2300; бан ~10–20 с вслед.
- **Топ ботов в окне:** 228 (25), 157 (21), 349 (20), 156 (20), 480 (20), 478 (16), 412 (16), 351 (16), 285 (16), 415 (16) — локальный weight ~20 — 1 `userTrades` каждый (вес 20).
- **-1003 в окне:** 143 строк (банное влияние на вход/закрытие — см. разбор ETHFI).
- **Ранее (20:47–21:05 UTC):** max used 1252, пики 20:50–20:51.
- **Баны Nov 25:** 00:17, 01:17, 02:17, 03:17, 04:17, 05:17, 06:17, 07:17, 08:17, 09:17 — ровно раз в час.
- **Выходы в окнах банов сегодня:** 1 (15:17:02, +0.160, REVERSE_BE); SL — 0.

### 19.9 Пуш из сервера (deploy key)
`git push` с VPS работает по SSH-ключу, привязанному к одному репозиторию:
- remote: `git@github-replit:osdal/replit_scalper.git`;
- `~/.ssh/config` → `Host github-replit` через `ssh.github.com:443` (работает при блокировке порта 22);
- ключ `~/.ssh/replit_scalper_deploy` (ed25519, права `600`); публичная часть добавляется в
  GitHub → Settings → Deploy keys с галочкой **Allow write access**;
- один ключ = один репозиторий (GitHub не разрешает переиспользовать тот же публичный ключ);
- отзыв — удалить deploy key в настройках репозитория.

### 19.10 Локальный архив
Старые бэкапы и черновики перенесены в `_attic/2026-11-19/` (41 файл: `_backup_api_*`, `trades.ts.*`,
`*.bak_*`, `tmp_*`, `pre-git-*.tar.gz` и т.п.). Ничего не удалено. `_attic/` и `*.bak_*` — в `.gitignore`.

### 19.11 Чек-лист после деплоя API
```bash
curl -s localhost:5001/api/healthz
curl -s localhost:5001/api/trading/status  | python3 -m json.tool | head -30
curl -s localhost:5001/api/live/drawdown
curl -s localhost:5001/api/live/daily-loss
docker exec replit_scalper-api-live python3 /app/bot/reconcile_pnl.py --hours 48   # dry-run
cd /opt/trading-bot && python3 -m unittest discover -s tests -t . -v
```
Ожидаемо: `wallet` одинаковый во всех трёх эндпоинтах (spread 0), `mismatched=0`, тесты `OK`.

### 19.12 Горячее перечитывание конфига (без рестарта бота)

**Проблема.** Дашборд пишет правки в `bot/configs/live/config_<symbol>.yaml`
(`PUT /api/bots/:symbol/config` → `updateYamlConfig`), но бот читал YAML **один раз при старте**
(`bot/main.py` → `load_config`). Изменение `position_size_pct` в UI не действовало, пока процесс
не перезапустят. Реальный кейс 19.11.2026: конфиги переписаны на `0.3` в 08:22, а боты, запущенные
в 07:28–07:31, продолжали считать старые `0.8%`.

**Решение.** `bot/config.py` → `reload_config_if_changed(cfg, path, logger)`:
- сравнивает `(st_mtime_ns, st_size)` файла; при изменении перечитывает YAML через `load_config()`;
- применяет **только runtime-safe поля** (`HOT_RELOAD_FIELDS`): сайзинг, потолки нотионала,
  `sl_pct`/`tp*` (для новых позиций), лимиты `max_positions`/`expired_after_minutes`/
  `position_loss_pct`/`total_loss_pct`, reverse-параметры, комиссии, LLM-настройки;
- структурные поля (`timeframe`, `leverage`, `mode`, периоды EMA/RSI/MACD/BB, HTF, `paper_balance`)
  **не применяет** и пишет `[CONFIG] changed but requires restart` — их смена на ходу сломала бы
  потоки данных и плечо на бирже;
- битый/недописанный YAML не роняет бота: старые значения остаются, mtime запоминается только после
  успешного применения, поэтому попытка повторится;
- в лог: `[CONFIG] hot reload applied | position_size_pct=0.8→0.3, ...`.

**Где вызывается:**
- `OrderManager.open_position()` — перед **каждым входом** (гарантия для сайзинга);
- фоновый watcher в `_run_live_or_paper()` раз в 5 с — чтобы риск-лимиты обновлялись и без нового входа.

**Ограничения:**
- код действует на процессе, запущенном **с этой версией**; уже работающие боты подхватят его
  только после своего рестарта (сам механизм — уже без рестартов);
- `leverage` из дашборда по-прежнему требует рестарта (плечо выставляется на бирже при старте);
- открытая позиция размер не меняет — сайзинг фиксируется при входе.

Тесты: `cd bot && python3 -m unittest discover -s tests -p 'test_config_hot_reload.py' -v` (6 тестов).

### 19.13 Депозит и дневная база

**Проблема.** База дня фиксируется один раз (`wallet − realized`) и хранится в
`data/daily_baseline_<env>.json`. Если после этого пополнить счёт, база остаётся старой:
19.11 при базе `9.3024` депозит `+32.25915` поднял кошелёк до `41.65`, а дневной лимит остался
`9.3024 × 10% = $0.93` — фактически 2.2 % от счёта вместо 10 %. Депозит при этом **не** попадал
в `net` (net считается по PnL), поэтому «прибыли» не появлялось — но и риск-бюджет не рос.

**Решение.** `lib/dailyRisk.ts`:
- `transfersNetSince(since, now)` читает `/fapi/v1/income` по `TRANSFER` и `INTERNAL_TRANSFER`
  от `max(baseline.ts, начало дня по Киеву)`; сумма — `transfers_usd`;
- эффективная база = `baseline.balance + transfers_usd`; от неё считается лимит;
- `net` по-прежнему = `realized + unrealized` (депозит/вывод не прибыль и не убыток);
- кэш 60 с (успех) / 5 с (ошибка), чтобы `/api/trading/check` не дёргал биржу на каждый сигнал;
- в `/api/live/daily-loss` добавлены поля `baseline_stored` (как в файле) и `transfers_usd`.

Пример 19.11.2026 после депозита: база `9.3024 + 32.2591 = 41.5615`, лимит `$4.16` (10 %),
`net ≈ 0`, `remaining ≈ $4.16`. Депозит подхватывается в пределах минуты после зачисления.

Важно: база и лимит — про **капитал дня**; размер новой позиции считается отдельно от
`availableBalance` (§3.1, §19.12), поэтому депозит увеличивает и его.

---

## 20. Внутренний счёт: предоплата и комиссия 10% (модель B)

### 20.1 Зачем

Внутренний счёт — это **предоплата обслуживания**, а не кошелёк с торговой прибылью. Прибыль от торговли остаётся на биржевом счету клиента (Bridge/Binance) и **никуда не зачисляется**. Платформа берёт свою долю иначе: с предоплаченного баланса списывается 10% от прибыли каждой закрытой сделки.

Баланс пополняется **только вручную**: сейчас это делает владелец, в будущем — сам клиент через кабинет. Поэтому при балансе ≤ 0 бот не должен открывать новые входы (блокировка — этап 5); текущая позиция доторговывается.

### 20.2 Как считается комиссия

| Параметр | Значение |
|---|---|
| Комиссия платформы | `clients.fee_pct` = 10% от `pnl` **каждой** прибыльной закрытой сделки |
| Что считается прибылью | Закрытая сделка с `pnl > 0` (pnl уже включает комиссии биржи) |
| Убыточная сделка | С внутренним счётом ничего не происходит |
| Пополнение | Только `topup`/`gift`/`adjustment` вручную; торговля баланс не пополняет |
| High-water mark | `cum_pnl_usd`/`hwm_pnl_usd` — справочная статистика PnL, **не влияет** на комиссию |

**Пример:**
- Баланс 100, сделка +10 → комиссия 1 → баланс 99.
- Сделка −5 → баланс 99 (без изменений).
- Сделка +20 → комиссия 2 → баланс 97.

Баланс может уйти в минус — это долг клиента перед платформой; новые входы при этом блокируются (этап 5).

### 20.3 Где берутся данные

При закрытии сделки через API (`PATCH /api/trades/:id`, переход `open → closed`, `status != 'rejected'`) сервер автоматически:
1. Берёт `bot_id` сделки и находит `bots.client_id` (не по символу — символы у разных клиентов могут совпадать).
2. Читает `clients.fee_pct` (по умолчанию 10).
3. Если `pnl > 0`, списывает `fee_pct% × pnl` с `client_accounts.balance_usd`.
4. Пишет операцию `type='fee'` в `ledger` с `idempotency_key = fee:trade:<tradeId>`.
5. Обновляет справочный `cum_pnl_usd` (пересчётом из всех закрытых сделок клиента) и `hwm_pnl_usd`.

Списание **идемпотентно**: уникальный ключ в `ledger` не даёт списать комиссию дважды при повторных PATCH той же сделки (refinalize после residual flat, ручной ретрай, синхронизация PnL). `rejected`-сделки и повторные PATCH незакрытых сделок игнорируются.

Бот на Python не знает о комиссии — он просто закрывает сделку и пишет `pnl` в БД. Списание происходит на стороне API.

### 20.4 База данных

| Таблица | Назначение |
|---|---|
| `clients` | Клиенты платформы: `email`, `role`, `status`, `fee_pct`, `gift_usd` |
| `client_accounts` | `balance_usd` (предоплата), `cum_pnl_usd`, `hwm_pnl_usd` |
| `ledger` | Журнал: `topup`/`gift`/`fee`/`adjustment`/`refund`, `idempotency_key` UNIQUE |
| `audit_log` | Кто и когда изменил баланс/ключи/ботов |

Легаси-таблицы `users`, `user_internal_accounts`, `internal_transactions` (модель A «баланс = зачисленная прибыль») остаются как архив и в биллинге **не участвуют**. Их строки при переходе обнулены. Исходный код старой модели (`lib/internalAccount.ts`) удалён.

### 20.5 API (порт 5001, live)

| Метод | Путь | Описание | Авторизация |
|---|---|---|---|
| `GET` | `/api/internal-account/me` | Баланс + последние 100 операций (клиент `system@local`) | нет (внутренний API) |
| `GET` | `/api/internal-account/statement?limit=200` | Полная выписка операций | нет (внутренний API) |
| `POST` | `/api/internal-account/topup` | Ручное пополнение: `amountUsd`, [`clientId`], [`reason`], [`idempotencyKey`] | `x-admin-token` |
| `POST` | `/api/internal-account/credit` | Удалён: старое начисление прибыли | `410 Gone` |

Пополнение работает только если в окружении API задан `INTERNAL_ACCOUNT_ADMIN_TOKEN`; запрос должен передать его в заголовке `x-admin-token`. Без переменной роут отвечает `503`. Порт 5001 слушается на всех интерфейсах, поэтому держать money-endpoint без токена небезопасно. Штатное списание комиссии идёт автоматически из `PATCH /trades/:id` и токен не требует.

Регистрация клиентов — через Telegram (§23), а не через старые `/register`/`/login`, которых в API не было.

### 20.6 Пример с телефона (curl)

```bash
# Баланс и последние операции
curl http://<IP-сервера>:5001/api/internal-account/me

# Полная выписка
curl http://<IP-сервера>:5001/api/internal-account/statement?limit=200

# Ручное пополнение (нужен INTERNAL_ACCOUNT_ADMIN_TOKEN в .env)
curl -X POST http://<IP-сервера>:5001/api/internal-account/topup \
  -H "Content-Type: application/json" \
  -H "x-admin-token: ВАШ_АДМИН_ТОКЕН" \
  -d '{"amountUsd":100,"reason":"Пополнение счёта"}'
```

Пример ответа `/me`:
```json
{
  "account": {
    "id": 1,
    "user_id": 1,
    "client_id": 1,
    "balance_usd": 97.0,
    "cum_pnl_usd": 25.0,
    "hwm_pnl_usd": 25.0,
    "high_water_mark_usd": 25.0
  },
  "transactions": [
    {"type": "fee", "amount_usd": -2.0, "balance_after_usd": 97.0, "related_trade_id": 51829},
    {"type": "fee", "amount_usd": -1.0, "balance_after_usd": 99.0, "related_trade_id": 51827},
    {"type": "topup", "amount_usd": 100.0, "balance_after_usd": 100.0}
  ]
}
```

### 20.7 Ограничения

- Комиссия списывается при закрытии сделки через API (`PATCH /trades/:id`). Боты закрывают сделки именно так (включая reverse-цепочки и внешние закрытия), поэтому штатные закрытия покрыты. Не покрыт случай, когда сделку закрыли на бирже вручную, а бот так и не пропатчил её (процесс был остановлен).
- Убыточные сделки не меняют баланс. `cum_pnl_usd` может быть отрицательным — это просто статистика.
- Внутренний счёт — отдельная платформенная бухгалтерия, не связан с выводом средств с Binance. Пополнение/вывод через `/fapi/v1/income` влияют на дневную базу риска (§19.13), но **не** на внутренний счёт.
- Пока не реализована блокировка новых входов при `balance_usd ≤ 0` (этап 5).

### 20.8 Переход с модели A (20.11.2026)

Старый баланс клиента №1 (≈$3.82 на момент перехода) был целиком сформирован зачислениями прибыли (`credit`/`commission`) — это противоречит модели B. При первом же старте после обновления `init-db`:

1. однократно обнуляет `client_accounts.balance_usd` (клиент №1) и legacy `user_internal_accounts.balance_usd`;
2. фиксирует `cum_pnl_usd`/`hwm_pnl_usd` на накопленном PnL клиента, чтобы комиссия не начислялась задним числом;
3. пишет в `ledger` маркер `model-b-reset:client:1` (`type='adjustment'`, сумма 0) — повторные рестарты и ручные пополнения не обнуляются.

Исторические строки `internal_transactions` остаются в БД для аудита, но больше не используются расчётом.

---

## 21. Работа с мобильного телефона

### 21.1 Что нужно

- SSH-туннель с Windows: `ssh oracle-bot` (пробрасывает порты `5001` и `5176` на `localhost`).
- С телефона открывать `http://localhost:5176` — дашборд live (красная тема, вкладка LIVE).
- Туннель должен быть активен, и ПК должен быть включен.

### 21.2 Если ПК выключен — сервер на VPS

API-сервер, боты и контейнер `replit_scalper-api-live` живут на сервере Oracle. Внутренний счёт и все API-эндпоинты доступны напрямую с телефона:
- API: `http://<IP-сервера>:5001/api/...` (plain HTTP; снаружи лучше через HTTPS-прокси)
- Дашборд live: `https://<IP-сервера>:5176` (если открыт наружу) или через SSH-туннель.

### 21.3 После рестарта контейнера api-live

**Важно:** рестарт контейнера `replit_scalper-api-live` убивает все live-боты (они дети процесса контейнера). Позиции на бирже остаются со своими SL/TP/backstop.

Что делать после рестарта:

1. Подождать, пока API поднимется (`healthz` вернёт `{"status":"ok"}`):
   ```bash
   curl -s http://localhost:5001/api/healthz
   ```

2. Запустить всех 21 бота вручную (через CLI с сервера или curl с телефона):
   ```bash
   SYMS="1000pepe apt arb atom doge dot fet fil hbar imx inj sol steem sui tao tia uni wif wld xrp zec"
   for s in $SYMS; do
     SYM="$(echo "$s" | tr '[:lower:]' '[:upper:]')USDT"
     curl -s -X POST "http://localhost:5001/api/bots/${SYM}/start"
     sleep 3
   done
   ```

3. Проверить, что боты живы и позиции подхватились:
   ```bash
   # количество живых процессов (должно быть 21)
   ps -eo cmd | grep 'main.py /app/bot/configs/live' | grep -v grep | wc -l
   # в БД (должно быть 21)
   sqlite3 data/bot_live.db "SELECT COUNT(*) FROM bots WHERE is_running=1;"
   ```

Боты подхватят свои позиции автоматически через `_sync_position_on_start()` — TP/SL и биржевые backstop-стопы восстанавливаются сами. Логи: `[SYNC] Restored saved levels`.

### 21.4 Горячее перечитывание конфига (§19.12)

Дашборд пишет правки в `bot/configs/live/config_<symbol>.yaml`; бот применяет их без рестарта (watcher раз в 5 с + перед каждым входом).
- **Безопасные поля** (применяются на ходу): `position_size_pct`, `sl_pct`, `tp*`, лимиты, reverse, LLM-настройки.
- **Требуют рестарта бота**: `leverage`, `timeframe`, `mode`, периоды индикаторов.
- Открытая позиция размер не меняет — сайзинг фиксируется при входе.

### 21.5 Дневной лимит с учётом депозита (§19.13)

Депозит/вывод с Binance увеличивают капитал дня и дневной лимит, но не считаются прибылью в `net`.
Проверить: `GET /api/live/daily-loss` — поля `baseline`, `baseline_stored`, `transfers_usd`, `limit`, `remaining_usd`, `tripped`.

### 21.6 Чек-лист «всё работает» (можно прочитать с телефона)

| # | Проверка | Команда | Ожидаемый результат |
|---|---|---|---|
| 1 | API здоров | `curl -s :5001/api/healthz` | `{"status":"ok"}` |
| 2 | Боты живы | `ps ... | wc -l` | `21` |
| 3 | is_running в БД | `sqlite3 ... "SELECT COUNT(*) FROM bots WHERE is_running=1;"` | `21` |
| 4 | Дневной лимит | `curl -s :5001/api/live/daily-loss` | `limit` ≈ 4.16, `tripped: false` |
| 5 | Внутренний счёт | `curl -H "x-session-token: ..." :5001/api/internal-account/me` | баланс + транзакции |
| 6 | Ошибок в логах | `docker logs --since 10m replit_scalper-api-live \| grep -i error` | пусто |

---

## 22. Мульти-клиентская платформа: фундамент (этап 1)

### 22.1 Зачем

До этапа 1 система была **однотенантной по символу**: `bots.symbol` был PRIMARY KEY, в `trades` не было владельца, комиссия искалась по символу. Два клиента не могли торговать BTC, а прибыль могла уйти чужому клиенту. Этап 1 закладывает фундамент, не меняя торговую логику.

### 22.2 Что изменилось в схеме

| Объект | Было | Стало |
|---|---|---|
| `bots` | `symbol` PRIMARY KEY | `id` PK (AUTOINCREMENT), `bot_key` UNIQUE, `client_id`; `UNIQUE(client_id, symbol)` |
| `trades` | только `symbol` | добавлен `bot_id` (атрибуция сделки инстансу) |
| `clients` | — | клиенты: `email`, `role`, `status`, `fee_pct`, `gift_usd`, `telegram_chat_id`, `auto_resume` |
| `client_api_keys` | — | зашифрованные ключи биржи, маска, права, статус проверки |
| `client_accounts` | — | `balance_usd` (предоплата), `cum_pnl_usd`, `hwm_pnl_usd` |
| `ledger` | — | журнал: `gift`/`topup`/`fee`/`adjustment`/`refund`, `idempotency_key` UNIQUE |
| `audit_log` | — | кто и что менял: ключи, баланс, боты |

`bot_key` — стабильное имя инстанса. Для клиента №1 (`system@local`) `bot_key = lower(symbol)`, например `btcusdt`. Поэтому старые URL, lock- и state-файлы продолжают работать без переименований. У второго клиента будет `c2_btcusdt`, и два процесса смогут торговать один символ.

### 22.3 Миграция

Выполняется автоматически в `init-db` при старте контейнера и **идемпотентна**:

1. Создаются платформенные таблицы (`CREATE TABLE IF NOT EXISTS`).
2. Создаётся клиент №1 `system@local` (role `owner`) и его счёт.
3. Если в `bots` нет колонки `id` — таблица перестраивается: `symbol PK` → `id/bot_key/client_id`, данные копируются, `bot_key = lower(symbol)`, `client_id = 1`. Перестройка идёт в транзакции (`BEGIN IMMEDIATE`/`COMMIT`), при ошибке — `ROLLBACK`.
4. `trades.bot_id` заполняется по символу для всех существующих строк (однократно, затем `WHERE bot_id IS NULL` не находит ничего).
5. Новые сделки (`POST /api/trades`) получают `bot_id` по символу; позже бот будет присылать `bot_id` напрямую.

Проверено на копии живой БД (11 950 сделок, 40 ботов): количество строк, `is_running`, `user_id`, `position_size_pct`, сумма PnL и число открытых сделок совпали; повторный запуск не изменил ни одной строки.

### 22.4 Этап 2: атрибуция по `bot_id`

- `PUT /api/trades/:id` при переходе `open → closed` ищет владельца по `trades.bot_id → bots.id`, а не по символу. Символ больше не уникален: при двух клиентах на BTCUSDT выборка по символу могла отдать чужого клиента.
- Fallback на символ остаётся только для старых строк без `bot_id`.
- Комиссия по-прежнему начисляется один раз на `trade_id` и только на переходе `open → closed` (`rejected` не кредитуются).
- `POST /api/trades` проставляет `bot_id` по символу (пока бот не присылает его сам).

Проверено на копии живой БД: вставка сделки TAOUSDT получила `bot_id=32`, владелец определился как `user_id=1, client_id=1, bot_key=taousdt`; тестовая строка удалена.

### 22.5 Этап 3: `bot_key` в путях, процессах и ключах

| Что | Как |
|---|---|
| state-файл | Python: `state_<env>_<BOT_KEY>.json`; API: `statePathForBot(symbol, bot_key)` — то же имя |
| lock-файл | `bot.lock.<env>.<BOT_KEY>` |
| конфиг | `configs/<env>/clients/<client_id>/<bot_key>.yaml`; если файла нет — легаси `config_<stem>.yaml` |
| PID-поиск | процессы индексируются по `bot_key`, парсятся и легаси `config_x.yaml`, и `clients/<id>/x.yaml` |
| ключи | `client_api_keys` расшифровываются AES-256-GCM; `BINANCE_API_KEY/SECRET` подставляются только в env процесса бота |
| логи | `logs/<env>/api_<bot_key>.log`, `api_<bot_key>_stdout.log` |

Защита от чужого конфига: для `client_id ≠ 1` запуск без per-client конфига запрещён (`per-client config ... not found`). Клиент №1 работает на прежних `config_<stem>.yaml`.

Проверено:

- `position_tracker._state_file` и `main._lock_file` без `BOT_KEY` дают прежние имена (`state_live_taousdt.json`, `bot.lock.live.taousdt`), с `BOT_KEY=c2_taousdt` — `state_live_c2_taousdt.json`;
- AES-256-GCM roundtrip и обнаружение подмены IV;
- PID-скан нашёл все 21 живых процесса, ключи совпали с `bots.bot_key`;
- `botPaths.configPath/statePath` для клиента №1 дают прежние пути.

Важно: старый `statePath(symbol)` строил `state_live_tao.json` (stem), тогда как Python всегда писал `state_live_taousdt.json`. Поэтому panic-очистка (`stopAllBots`) «промахивалась» и state выживал. Это поведение намеренно не менялось: паник-кнопка не должна стирать уровни открытых позиций. В kill-роуте теперь используется правильный `statePathForBot`, но файл только логируется и не удаляется.

### 22.6 Совместимость

- Торговый код, стратегия, reverse-цепочки и лимиты не менялись.
- Для клиента №1 API по-прежнему принимает символ (`/api/bots/BTCUSDT/start`), имена state/lock/логов не изменились.
- `user_internal_accounts`/`internal_transactions` (модель «баланс = накопленная прибыль») остаются архивом: биллинг переведён на `client_accounts`/`ledger`, старый `lib/internalAccount.ts` удалён (см. §20).
- `botProcesses` и `desiredRunning` в API всё ещё ключуются символом. Для двух клиентов на одном символе нужен переход на `bot_key` в реестре процессов — делать при добавлении клиента №2, вместе с роутами `/bots/:bot_key`.

### 22.7 Что дальше

- **Этап 4 (выполнено, 20.11.2026):** `ledger` + списание 10 % с каждой прибыльной сделки с предоплаченного баланса; `cum_pnl`/`hwm` справочно (см. §20). В плане осталось: `gift_usd` в дашборде.
- **Этап 5:** soft-stop при `balance_usd ≤ 0` (`reason=balance_depleted`), доторговка цикла.
- **Этап 6:** админка клиентов и кабинет.
- **Перед клиентом №2:** реестр процессов и роуты по `bot_key`; иначе одинаковый символ у двух клиентов столкнётся в `botProcesses`.

### 22.8 Проверка после применения

```bash
sqlite3 data/bot_live.db "SELECT COUNT(*) FROM bots;"                                  # 40
sqlite3 data/bot_live.db "SELECT COUNT(*), SUM(bot_id IS NULL) FROM trades;"            # 0 NULL
sqlite3 data/bot_live.db "SELECT id,email,role FROM clients;"                           # system@local|owner
sqlite3 data/bot_live.db "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='bots';"
ps -eo args= | grep -c 'bot/main.py'                                                    # 21 после запуска
```

### 22.9 Фактическое применение (19.11.2026, коммит `cf4ceb6`)

Миграция применена на живой БД при перезапуске `replit_scalper-api-live`:

```
Created client system@local (id=1)
Migrated bots → instances (id/bot_key/client_id), 47 columns
Done
```

До рестарта сохранены снимок и бэкап:
`/tmp/opencode/pre_restart_snapshot.txt`, `/tmp/opencode/bot_live_pre_restart.db`.

**Результат рестарта**

| Проверка | Результат |
|---|---|
| Боты | 21 процесс, `is_running=21`, `[start] ok=true` у всех 21 |
| Позиции восстановлено | 9 из 10: `Restored saved levels` → `TP limit already present` → `Backstop algo already live` |
| ZECUSDT | TP сработал во время простоя: `#53070` закрыт сверкой с биржей, `pnl=0.1265`, `exit_reason=TP1`, state удалён |
| Открытых сделок | 9; у всех есть state-файл, orphan-файлов нет |
| Heartbeat / stop_reason | свежий у всех 21 / пуст |
| Комиссия по `#53070` | `credit +0.1265`, `commission −0.0126` (10 %), баланс и HWM `0.7928` |
| Дубли | `credit`/`commission` — по одной на сделку; `rejected` с кредитом — 0 |
| `trades.bot_id` | заполнен у всех 12 479 сделок, битых ссылок нет |
| `bots.symbol ↔ trades.symbol` | несовпадений 0 |
| Платформенные таблицы | `clients=1`, `client_accounts=1`, ключи/журнал/аудит пусты |
| API | `/api/healthz` → ok; ошибок в логах нет |

**Проверка торговых инвариантов после рестарта**

- Лимит убытка позиции — 30 % депозита (осознанное решение владельца): `data/global_limits_live.json` → `max_position_loss_pct: 30`. Per-bot `position_loss_pct` не используется (`checkMaxDrawdown()` — no-op), поэтому значения 5 % в 4 конфигах не снижают порог.
- `EXPIRED_HARD_CLOSE_HOURS` не задан (0): принудительного закрытия протухших позиций в минус нет; закрытие только при `net ≥ комиссия выхода + clamp(0.5% × нотионал ноги, $0.04, $0.10)` (live), лимит всех открытых — 70.
- Дневной лимит — отдельный бюджет 10 % от базы (§19.7), граница Europe/Kyiv; на момент проверки `tripped=false`, `remaining_usd=4.49`. Не путать с лимитом убытка позиции.
- Плечо 75 и `position_size_pct=0.3` сохранились у всех 40 ботов.

**Известное ограничение:** при 21 боте встречается `[RATE_LIMIT] demand 70–80s` (общий лимит Binance, `positionRisk` = 5 вес на бота). При 40 ботах (5 клиентов × 8) нужен общий ограничитель запросов.

---


---

## 23. Регистрация пользователей через Telegram (20.11.2026)

Задача: дать людям возможность зарегистрироваться в боте самостоятельно — через Telegram,
на отдельной странице сайта (не на главной), а зарегистрированных видеть в админке
(`scalper-bot.duckdns.org` → вкладка **Пользователи**).

### 23.1. Что получилось (схема)

```
Браузер
  │
  ├─ https://osdal.duckdns.org/scalper-register/      ← страница WordPress (id=6)
  │     └─ <script src="/bot-api/registration/widget.js">
  │
  └─ /bot-api/registration/config|telegram|widget.js  ← Caddy → 127.0.0.1:5100
                                                         (сервис регистрации, Python)
Дашборд (scalper-bot.duckdns.org, за Basic auth)
  └─ /bot-api/registration/users|stats|users/:id      ← Caddy → 127.0.0.1:5100
                                                         + запись в data/bot_live.db
```

Ключевое решение: регистрация вынесена в **отдельный сервис**, а не в `api-live`.
Причина — рестарт `api-live` убивает всех live-ботов. Такой сервис можно
перезапускать в любой момент, торговля не затрагивается.

### 23.2. Файлы

| Путь | Что это |
|---|---|
| `/opt/trading-bot/services/registration/app.py` | HTTP-сервис (только stdlib Python), порт 5100 |
| `/opt/trading-bot/services/registration/widget.js` | Весь UI страницы регистрации (стили + логика), отдаётся по `/bot-api/registration/widget.js` |
| `/opt/trading-bot/services/registration/page-registration.html` | Пустой шаблон страницы WordPress (без header/footer) — копировать в тему |
| `/opt/trading-bot/services/registration/profile.py` | Публичная страница пользователя `/u/<slug>`: `get_profile`, `render_profile_html` |
| `/opt/trading-bot/services/registration/registration.service` | Копия systemd-unit для истории |
| `/etc/systemd/system/tradingbot-registration.service` | Живой unit (`enable`, `Restart=always`) |
| `/opt/trading-bot/data/registration_config.json` | Токен и username бота (**не в git**, создаётся вручную) |
| `/opt/trading-bot/logs/registration.log` | Лог сервиса |
| `/etc/caddy/Caddyfile` | Маршруты `/bot-api/*` (бэкапы `/etc/caddy/Caddyfile.bak-reg-*`) |

### 23.3. Настройка Telegram-бота (делает владелец)

1. В Telegram открыть **@BotFather** → `/newbot` → задать имя и username
   (username обязан заканчиваться на `bot`, например `osdal_scalper_bot`).
2. Скопировать токен вида `1234567890:AA...`.
3. В @BotFather: `/setdomain` → выбрать бота → `osdal.duckdns.org`
   **Без этого шага кнопка «Войти через Telegram» не отрисуется.**
4. Положить токен в `data/registration_config.json`:

```json
{
  "bot_token": "1234567890:AA...",
  "bot_username": "osdal_scalper_bot",
  "bot_name": "OSDAL Scalper"
}
```

Перезапуск не нужен — конфиг читается на каждый запрос. Проверка:

```bash
curl -s https://osdal.duckdns.org/bot-api/registration/config
# {"ready":true,"bot_username":"osdal_scalper_bot",...}
```

Права на файл: `chmod 600` (внутри токен).

### 23.4. Как выглядит регистрация для пользователя

1. Открывает `https://osdal.duckdns.org/scalper-register/`.
2. Видит карточку «Регистрация доступа к торговому боту», жмёт **Войти через Telegram**.
3. Подтверждает вход в Telegram.
4. Сервис проверяет подпись (`HMAC-SHA256` от токена бота), создаёт аккаунт
   и показывает «Готово! Регистрация завершена» + кнопку «Открыть бота в Telegram».
5. Пользователь нажимает в боте **Start** — после этого ему можно писать.

Статус по умолчанию — `active` (регистрация = доступ, без ручного подтверждения).
Заблокировать можно в админке (см. 23.6).

### 23.5. API сервиса

| Метод | Путь | Доступ | Назначение |
|---|---|---|---|
| GET | `/registration/health` | публично | `{"ok":true}` |
| GET | `/registration/config` | публично | `ready`, `bot_username`, `bot_name` |
| GET | `/registration/widget.js` | публично | UI страницы регистрации |
| POST | `/registration/telegram` | публично | Проверка подписи Telegram + создание/вход пользователя |
| GET | `/registration/users?limit=500` | админка | Список пользователей + баланс + число ботов |
| GET | `/registration/stats` | админка | Всего / активных / через Telegram / заблокировано |
| PATCH | `/registration/users/:id` | админка | `{"status":"active"\|"blocked"}` |
| GET | `/registration/profile/:slug` | публично | Публичные данные пользователя (имя, баланс, боты, согласие) |
| GET | `/u/:slug` | публично | HTML-страница пользователя (светлая тема Telegram) |
| POST | `/registration/notify` | админка | `{telegram_id, text}` → отправить сообщение одному пользователю |
| POST | `/registration/broadcast` | админка | `{text}` → рассылка всем согласившимся (~20 msg/sec) |

Снаружи: на `osdal.duckdns.org` открыты `config`, `telegram`, `health`, `widget.js`,
`/registration/profile/*` и `/u/*` (матчер `@botApiPublic` + `handle /u/*` в Caddyfile).
Админские ручки (`/users`, `/stats`, `/notify`, `/broadcast`, `/users/:id`) доступны
только на `scalper-bot.duckdns.org` / `92-5-180-72.sslip.io`, где Caddy требует Basic auth.

### 23.6. Где смотреть зарегистрированных

Дашборд → вкладка **Пользователи**:

- 4 счётчика: Всего / Активных / Через Telegram / Заблокировано;
- таблица: аватар и имя, `@username`, Telegram ID, статус, внутренний баланс,
  число ботов, дата регистрации, кнопка **Заблокировать/Разблокировать**;
- список обновляется при открытии и раз в 60 с (кнопка «Обновить» — вручную).

Данные берутся из тех же таблиц `users` / `user_internal_accounts`, что и
внутренний счёт (§20), поэтому баланс и комиссия 10 % работают сразу.

### 23.7. Изменения в БД

`users` дополнена колонками (миграция идемпотентная, выполняется при старте сервиса):

```
telegram_id INTEGER, telegram_username TEXT, first_name TEXT, last_name TEXT,
photo_url TEXT, phone TEXT, notes TEXT,
status TEXT NOT NULL DEFAULT 'active', source TEXT NOT NULL DEFAULT 'telegram',
last_login_at TEXT, registered_via TEXT,
consent_messages INTEGER NOT NULL DEFAULT 0, consent_at TEXT
```

Плюс уникальный частичный индекс `idx_users_telegram_id` (по `telegram_id IS NOT NULL`).

При регистрации создаётся:

1. `users` — `email = tg<telegram_id>@telegram.local`, `role='buyer'`, `status='active'`;
2. `user_internal_accounts` — баланс 0, HWM 0;
3. запись в legacy-модели `clients` (role `client`, `fee_pct=10`, `telegram_chat_id=<id>`)
   и `client_accounts` — чтобы пользователь сразу был виден будущему биллингу (§22).

Повторный вход обновляет имя/username/фото/`last_login_at`, дублей не создаёт.
Уже зарегистрированный пользователь получает `already_registered: true`.

### 23.8. Эксплуатация

```bash
systemctl status tradingbot-registration     # состояние
systemctl restart tradingbot-registration    # перезапуск (ботов не трогает)
tail -f /opt/trading-bot/logs/registration.log
curl -s localhost:5100/registration/stats
```

Проверка страницы:

```bash
curl -s https://osdal.duckdns.org/scalper-register/ | grep osd-register-root
curl -s -o /dev/null -w '%{http_code}\n' https://osdal.duckdns.org/bot-api/registration/widget.js
```

После правки `widget.js` перезапуск не нужен (файл читается на каждый запрос),
после правки `app.py` — `systemctl restart tradingbot-registration`.

При пересоздании контейнера WordPress (том `wp_data` сохраняется, но тема может
обновиться) заново положить шаблон:
```
docker cp services/registration/page-registration.html wp_osdal_app:/var/www/html/wp-content/themes/twentytwentyfive/templates/page-registration.html
```
и выставить мета `_wp_page_template = page-registration` для страницы `scalper-register`.

### 23.9. Проверено

- подпись с неверным `hash` → `400 «Подпись Telegram не совпала»`;
- корректно подписанный payload → `200`, создан пользователь, `user_internal_accounts`
  и `clients`/`client_accounts`; повтор → `already_registered=true`, дублей нет;
- `PATCH /registration/users/:id` → `{"ok":true,"status":"blocked"}`;
- публичные ручки `config`/`widget.js` отдаются по HTTPS, админская ручка на
  `osdal.duckdns.org` → `404`, на `scalper-bot.duckdns.org` без пароля → `401`.

### 23.10. Внешний вид (20.11.2026)

- Страница `/scalper-register/` рендерится по пустому шаблону `page-registration`
  (только `post-content`, без header/footer/меню/сайдбара WordPress) —
  никаких артефактов блога.
- Виджет (`widget.js`) задаёт **светлую тему в стиле Telegram**:
  белая карточка на светло-голубом фоне `#eef3f8`, акцент Telegram-синий
  `#2AABEE`, мягкая тень, скругления 16px.
- Карточка центрируется по вертикали и горизонтали (flex, min-height 100vh).
- `document.title` = «Регистрация доступа».
- Стили изолированы под `#osd-register-root`, поэтому тема WordPress не ломает вёрстку.

### 23.11. Согласие на получение сообщений (21.11.2026)

- На странице регистрации перед кнопкой «Войти через Telegram» пользователь
  обязан отметить чекбокс «Я согласен(а) на получение сообщений от бота».
  Без отметки виджет не монтируется, а колбэк `osdOnTelegramAuth` отказывает
  в регистрации с ошибкой.
- В payload передаётся `consent: true`; сервис сохраняет `consent_messages=1`
  и `consent_at` (UTC) в `users`. Повторный вход только повышает флаг
  (никогда не сбрасывает его в 0).
- Телеграм-виджет вызывается с `data-request-access="write"` — нативный
  запрос на право писать пользователю.
- Приветственное сообщение и любые рассылки отправляются **только**
  пользователям с `consent_messages=1` (и только тем, кто нажал Start у бота —
  иначе `sendMessage` тихо не проходит). Это защищает аккаунт от бана
  за спам.
- В дашборде (вкладка «Пользователи») добавлена колонка «Согласие» (✓/—).
- Миграция: колонки `consent_messages INTEGER NOT NULL DEFAULT 0`,
  `consent_at TEXT` (идемпотентно, при старте сервиса).

### 23.12. Защита от бана и управление уведомлениями (21.11.2026)

- Фоновый поток `poll_updates_loop` опрашивает `getUpdates` (long polling)
  и обрабатывает `callback_query` (кнопки «Отписаться»/«Подписаться») и
  команды `/start`, `/stop`, `/subscribe`, `/unsubscribe`.
- При `403 Forbidden` (пользователь заблокировал бота) вызывается
  `mark_user_blocked`: `status='blocked'`, `consent_messages=0` — больше
  не шлём.
- Приветственное сообщение содержит inline-кнопку «🔕 Отписаться»;
  при отписке — «🔔 Подписаться снова».
- Эндпоинты (админские, за Basic auth на scalper-bot):
  - `POST /registration/notify` — `{telegram_id, text}` → одному пользователю
    (проверяет согласие и статус).
  - `POST /registration/broadcast` — `{text}` → всем согласившимся
    (~20 msg/sec, возвращает счётчики sent/blocked/failed).
- Хелперы: `notify_user`, `notify_all`, `mark_user_blocked`.

### 23.13. Личная страница пользователя (21.11.2026)

- Каждому зарегистрированному пользователю создаётся страница
  `https://osdal.duckdns.org/u/<slug>`, где slug = telegram_username
  (или `tg<telegram_id>` если username нет).
- Страница отдаётся сервисом регистрации (Caddy: `/u/*` → 127.0.0.1:5100),
  без WordPress — светлая тема в стиле Telegram, карточка с именем,
  аватаром, балансом, HWM, числом ботов, статусом, согласием, датой.
- JSON: `GET /registration/profile/<slug>` (публичный).
- В ответе регистрации и в `RegisteredUser` добавлены `profile_slug` /
  `profile_url` (`/u/<slug>`).
- Виджет показывает кнопку «Моя страница» после успешной регистрации;
  в дашборде имя пользователя — ссылка на его страницу.
- Приветственное сообщение в Telegram содержит ссылку на страницу.

### 23.14. Откат

```bash
sudo cp /etc/caddy/Caddyfile.bak-reg-<дата> /etc/caddy/Caddyfile && sudo systemctl reload caddy
sudo systemctl disable --now tradingbot-registration
```

Страница WordPress останется, но покажет «Регистрация пока не открыта» — это
штатное состояние при `ready=false`.

## 24. Live: вес Binance, reconcile PnL и дневной лимит (27.11.2026)

- **Причина банов 25–26.11:** cron `reconcile_pnl.py` запускался в `:17` без
  общего gate и без бюджета веса — до 35 weight на символ; при 60 ботах это
  складывалось с их запросами и уводило IP в бан (пик 2240/2400).
- **Фикс reconcile:** `bot/reconcile_pnl.py` читает общий gate, ждёт вес <1000,
  считает свой бюджет (income 30 + trades 5 на символ, лимит 300), не стартует
  при gate ≥1400, останавливается на -1003/418/429.
- **Cron:** `22 * * * * ... --hours 3 --apply --limit 20` — тихая минута :22
  (вне 15-минутных всплесков :00/:15/:30/:45), лог `data/pnl_reconcile_cron.out`.
- **Инцидент 25.11 22:00 UTC:** дневной kill-switch сработал на переносе
  плавающего убытка (net включал unrealized) и остановил флот; фантомные
  строки закрывались с `pnl=0`, часть реализованного убытка осталась в
  открытых циклах — поэтому `SUM(pnl)` не совпадал с биржей.
- **Текущее состояние:** дневной лимит **выключен** (`DAILY_LOSS_ENABLED=false`
  в `.env.live`; в БД `bots.total_loss_pct=100`). Входы по daily не блокируются,
  kill-switch не останавливает ботов.
- **Как включить обратно:** убрать/поставить `DAILY_LOSS_ENABLED=true` в
  `.env.live`, вернуть `total_loss_pct` ботов (например 10), перезапустить
  api-server. До рестарта флаг не применяется.

## 25. Итоги расследования 27–28.11.2026

- **Биржа 11–28.11** (`data/daily_exchange_pnl.csv`): realized **+32.76**, commission **−29.39** (~90% выручки), funding **−0.06**, TRANSFER **+46.56**, торговый net **+3.31**. Рост кошелька ~9→58 почти целиком пополнения (19.11 +32.26, 22.11 +14.30).
- **БД против биржи:** `trades.pnl` за период ≈ **+77**, выше биржи на ~70–75; причина не найдена. Исключено: двойной учёт, TZ (бот пишет UTC), `limit=50` income, окно 48 ч. Расхождение в глубоких (d≥4) и долгих (>24 ч) цепочках и в 36 строках `pnl=0` от 26.11 22:01 (биржевой net по ним ≥ −18.7, неполно). Винрейт/добавку/кап/глубину по БД не оценивать. Основная метрика — `data/daily_exchange_pnl.csv`.
- **Комиссии:** maker **0.020%**, taker **0.050%**, feeBurn включён. На 8 символах за 7 дней: входы 100% taker (1.47), TP 100% maker (0.49), стопы/дедлайн/маркет-закрытия taker (2.62, ~57%). Перевод входов на maker — порядка **+$5/нед**, не рычаг.
- **Лимиты:** дневной лимит выключен (`total_loss_pct=100` в БД, `DAILY_LOSS_ENABLED=false` в `.env.live`, на диске main). Остаётся лимит цепочки `max_position_loss_pct=30%` от кошелька цикла (≈$17.5); общего лимита по всем цепочкам нет.
- **Экспозиция:** нотионал открытых **781** при кошельке 58.5 (**13.4×**), пик **1321 (22.6×)**, cross, margin ratio 14%, ближайшая ликвидация >130% от цены.
- **Кап нотионала $50:** 200 срабатываний за 7 дней, 118 из 150 привязанных — глубины 4–6; глубокие с капом 31 цикл Σ −11.3, без капа 56 циклов Σ +0.3. Причинность не доказана; кап не менять без эксперимента (5–10 символов, 2 недели).
- **Лимиты входов:** `max_positions=30` отклонил 7561 сигнал за 7 дней; исходы симуляции пишутся в `data/rejected_sim_live.csv` (после рестарта ботов).
- **Отложено до рестарта ботов** (контейнер не рестартовать без нужды: все боты внутри него; сами не поднимутся — `AUTO_RESTART_BOTS=false`; старт через `start-staggered`, пачки по 10 с паузой 25 с): `EXPIRED_MIN_PROFIT_MAX_USD` 0.10→0.20 (за 3 дня не изменил бы ни одного закрытия), CSV отклонённых сигналов, правка гонки заголовка CSV.
- **Не влиты** (гипотезы не подтвердились): `fix/daily-loss-rollover`, `fix/cycle-pnl-full`, `fix/stale-close-window`, `fix/log-chain-legs`.
- **Cron:** `22 * * * *` reconcile_pnl (`--hours 3`, бюджет 300 weight, пропуск при gate≥1400); `26 3 * * *` daily_exchange_pnl (`--days 2 --budget 90`).
- **Критерий дальше:** 3–4 недели net по `daily_exchange_pnl.csv` без TRANSFER; если не выше нуля с запасом — пересматривать стратегию, а не добавки и капы.
- **Исправлено после публикации раздела (28.11):** `-4400` добавлен в transient-лимиты (`rate_limit.py`), guard входа при живой позиции и аудит `quant_rule_4400` (`order_manager.py`, коммит `6dc70e1`); ожидание флэта биржи перед разворотом, 5 попыток (`main.py`, коммит `1e5149c`). Оба коммита в main, начнут действовать после рестарта ботов.

## 26. Добавление объёма к открытой позиции (ручная операция)

### 26.1. Зачем это нужно

Бывает, что позиция «зависла»: цена ушла против входа и стоит на месте
часами. Ждать её возврата к старому тейк-профиту долго, а стоп стоит далеко —
до разворота (реверса) тоже далеко.

Кнопка **«Объём»** во вкладке **Trades** у открытой live-сделки позволяет
подтолкнуть такую позицию:

- докупить объём в ту же сторону — средний вход сдвигается к текущей цене;
- вместе с этим **пересчитать и приблизить к цене и стоп, и тейк-профит**;
- в итоге позиция либо быстрее закрывается по цели, либо быстрее уходит
  в следующую ногу реверса.

Это **не** «усреднение ради усреднения»: вы заранее видите новые уровни
стопа и тейка и только потом решаете, отправлять ли операцию.

### 26.2. Как это выглядит в дашборде

1. Откройте вкладку **Trades**. У открытой live-сделки в последней колонке
   есть кнопка **«Объём»**.
2. Введите **сумму добавки в USDT**.
3. Нажмите **«Пересчитать»**. Бот посчитает новые уровни и покажет таблицу
   «Сейчас → После добавки»: средний вход, объём, стоп (виртуальный и
   биржевой), тейк-профит, расстояние до стопа/тейка в процентах, **убыток
   при достижении стопа отдельно по текущей ноге и по всей позиции (циклу)**
   и сколько осталось до лимита убытка. Биржа при этом **не трогается**.
4. Если всё устраивает — нажмите **«Отправить на биржу»**. Только теперь
   выполняется реальная операция.

Пока не нажали «Пересчитать», кнопка отправки недоступна — чтобы нельзя было
отправить объём, которого вы не видели в новых уровнях.

### 26.3. Что означает «сумма в USDT»

Это **размер позиции** (нотионал), а не маржа. Пример: добавляете 5 USDT при
плече 75× — на бирже это займёт около 0,07 USDT маржи. Объём в монетах бот
считает сам: `сумма / текущая цена`, затем округляет вниз по шагу лота пары.
Если после округления получается 0 или размер меньше минимума биржи — бот
честно скажет об этом и ничего не отправит.

### 26.4. Как считаются новые уровни

- **Средний вход.** Взвешенное среднее: старый объём по старой цене плюс
  новый объём по текущей цене. Биржа считает так же, поэтому после операции
  вход в дашборде совпадёт с биржей.
- **Стоп (SL).** Сохраняется **текущий риск в долларах**: старый объём ×
  расстояние от входа до стопа. Объём стал больше — значит тот же убыток в
  долларах наступает при меньшем движении цены, и стоп встаёт **ближе** к
  цене. Если позиция глубоко в минусе, стоп ставится чуть позади текущей
  цены, чтобы не сработать мгновенно (тогда риск в долларах будет больше
  прежнего — это показывается в таблице).
- **Убыток при стопе.** В таблице два отдельных числа:
  - **по текущей ноге** — `(новый SL − новый средний вход) × новый объём`
    (для SHORT знак обратный);
  - **по позиции (циклу)** — реализованный PnL прошлых ног цикла плюс убыток
    текущей ноги на новом SL.
  Отрицательное значение — убыток, положительное — прибыль. Комиссия
  закрытия в этих числах не учитывается; для сравнения «до/после» это
  одинаково для обеих колонок.
- **Тейк-профит (TP).** Для reverse-цепочки — безубыток всей цепочки плюс
  заданный процент прибыли (та же формула, что у бота). Для обычной позиции —
  вход ± `tp1_pct`.
- **Биржевой стоп-предохранитель (backstop).** Ставится позади виртуального
  стопа на `exchange_sl_backstop_pct` — на случай, если бот недоступен.
  По какой цене тикает триггер, задаёт `exchange_sl_backstop_working_type`:
  `CONTRACT_PRICE` (по умолчанию, last price) или `MARK_PRICE`. На тонких
  парах mark price уходит от контрактной цены, и стоп по `MARK_PRICE`
  снимает позицию раньше реальной цены (WLFI 12.12: mark 0.006574 при
  контрактной 0.00654, убыток вместо удержания позиции). При старте бот
  сверяет `workingType` живого стопа с конфигом и переставляет стоп,
  если тип отличается (`[SYNC] Backstop workingType=... — re-placing stop`).

### 26.5. Что происходит на бирже по кнопке «Отправить»

1. Снимается старый тейк-профит (лимитный ордер), чтобы не осталось двух
   целей на разный объём.
2. Отправляется рыночный ордер в ту же сторону на рассчитанный объём.
3. Бот дожидается подтверждения нового объёма и среднего входа с биржи.
4. Ставится новый тейк-профит на **весь** новый объём.
5. Переставляется биржевой стоп-предохранитель под новый стоп.
6. Обновляются объём, средний вход, стоп и тейк в памяти бота (это источник
   истины) и в строке сделки в дашборде.

Если рыночный ордер не исполнился, старый тейк-профит возвращается — позиция
не остаётся без цели.

### 26.6. Защита от ошибок

- Если бот не запущен, команда не «выстрелит» позже: файл-команда старше
  60 секунд отбрасывается, а сервис удаляет свой файл по таймауту.
- Между «Пересчитать» и «Отправить» бот повторно сверяет позицию. Если её
  успели закрыть или объём изменился — операция отменяется, новый ордер не
  отправляется.
- В окне расчёта показываются предупреждения: тейк дальше 60% от цены, стоп
  ближе 0.3% к цене, лимит убытка уже исчерпан, нотионал после добавки
  больше $5000.

### 26.7. Риски, о которых надо помнить

- Добавка к убыточной позиции увеличивает убыток при том же движении цены.
- Следующая нога реверса считается от увеличенного объёма — она тоже станет
  больше.
- Лимит убытка позиции (`max_position_loss_pct`, сейчас 30% от кошелька
  цикла) закрывает **весь цикл**, а не открывает новую ногу. Реверс идёт
  только по стопу.
- Операция не гарантирует прибыль — она лишь меняет геометрию уровней.

### 26.8. Где это в коде и как обслуживать

- `bot/scale_command.py` — исполняет команду **внутри процесса бота**
  (чтобы не было гонки со state). Слушает файл раз в секунду.
- `services/scale/app.py` — мост между дашбордом и ботом (только стандартная
  библиотека Python), слушает `127.0.0.1:5200`.
- Обмен идёт через общий том: `data/scale_cmd/<SYMBOL>.json` (команда) и
  `data/scale_cmd/<SYMBOL>.result.json` (ответ).
- `tradingbot-scale.service` — systemd-юнит сервиса-моста.
- Caddy отдаёт `/scale-api/*` наружу на `scalper-bot.duckdns.org` (и
  резервный `92-5-180-72.sslip.io`) за Basic auth.

Проверка:

```bash
systemctl status tradingbot-scale.service
tail -n 50 /opt/trading-bot/logs/scale.log
curl -s http://127.0.0.1:5200/health
```

В логе бота операция видна строками `[SCALE] command received`,
`[SCALE] add volume start`, `[SCALE] add volume done` (или `command failed`
с причиной).

После правок `bot/scale_command.py` или `bot/main.py` изменения вступят в силу
только после перезапуска ботов (новые процессы читают файлы при старте).
Сервис-мост перезапускается отдельно: `systemctl restart tradingbot-scale`.

### 26.9. Убавление объёма позиции (ручная операция)

Иногда имеет смысл не докупать, а **уменьшить** объём убыточной позиции —
например, чтобы частично зафиксировать убыток и освободить маржу, или чтобы
уменьшить риск при приближении к стопу.

Кнопка **«Объём»** во вкладке **Trades** теперь имеет переключатель
**«Добавить / Уменьшить»**. В режиме «Уменьшить»:

1. Введите **сумму убавления в USDT** (это нотионал части позиции для
   закрытия, не маржа).
2. Нажмите **«Пересчитать»**. Бот покажет таблицу «Сейчас → После убавления»:
   новый объём, средний вход (он не меняется — закрывается часть позиции),
   новый стоп (отходит **дальше** от цены, т.к. при меньшем объёме тот же
   риск в долларах требует большего движения цены), новый тейк, убыток при
   стопе по ноге и по позиции.
3. Если всё устраивает — нажмите **«Уменьшить на биржу»**. Бот отправит
   рыночный ордер в сторону противоположную позиции на рассчитанный объём
   (Binance при qty ≤ текущего объёма просто уменьшит позицию), затем
   переустановит тейк и стоп-предохранитель на новый объём.

Защита:
- Позицию нельзя убавить целиком — должен остаться остаток > 0. Полное
  закрытие — отдельная операция.
- Сумма убавления ограничена тем же лимитом, что и добавка
  (`SCALE_MAX_ADD_USDT`, по умолчанию $1000).
- Между «Пересчитать» и «Уменьшить» бот повторно сверяет позицию — если она
  изменилась, операция отменяется.
- В логе бота операция видна строками `[SCALE] command received`,
  `[SCALE] reduce volume start`, `[SCALE] reduce volume done` (или
  `command failed` с причиной).

## 27. Рекомендательные ATR и EMA20 (08.12.2026)

Это **подсказки для оператора**, а не новая стратегия. Торговая логика ботов
не менялась: боты принимают решения по-прежнему, а ATR/EMA20 только
показываются в дашборде.

### 27.1. Что видно в карточке бота

Под ценой добавлены две строки:

- **ATR 14** — волатильность символа в процентах от цены. Рядом бейдж
  `LOW / MID / HIGH`: это положение текущего ATR% в **собственной** истории
  символа (последние ~200 баров), а не единый порог для всех монет.
- **EMA20** — значение скользящей средней по close, отклонение цены от неё
  в процентах и стрелка направления (`↑` рост, `↓` падение, `→` флэт).
  Наклон считается за последние 10 баров.

Если данных ещё нет, карточка честно пишет `нет данных` — это не ошибка бота.

### 27.2. Вкладка «Рекомендации»

В нижней панели появилась вкладка **Рекомендации**. В ней — все символы,
которые ведёт дашборд, по умолчанию **по убыванию рекомендательного балла**.
Можно пересортировать по ATR%, отклонению от EMA20, ходу за 12 ч (×ATR) или
по алфавиту, а также отфильтровать запущенные/остановленные/с позицией/без.

Балл 0–100 отвечает на вопрос «идёт ли движение на 4h **сейчас**». Он больше
не использует накопленный наклон EMA20 за 10 баров (40 ч): тот держал балл
95+ ещё 1–2 дня после окончания движения, и в кандидаты авто-режима попадали
монеты, которые уже стояли в боковике.

- `ход 12ч = (close_now / close_3_бара_назад − 1) × 100%` — по трём последним
  **закрытым** 4h-барам;
- `сила    = min(|ход 12ч| / (1.0 × ATR%), 1)` — ход на один ATR за 12 часов
  и больше = максимум;
- `чистота = |close_now − close_3_бара_назад| / Σ|close_i − close_{i−1}|` —
  эффективность хода (Kaufman ER): 1.0 = движение без откатов, 0.2 = пила;
- `балл    = 100 × сила × чистота`.

Сила и чистота **перемножаются**, а не складываются: большой, но рваный ход
высокого балла не получит. Пила — единственный источник риска, поэтому
чистота напрямую гасит балл. ATR здесь — **знаменатель шума**, а не бонус за
волатильность. Если ATR/чистота ещё не посчитаны, балл = `null` (символ не
кандидат).

Порог авто-режима 95 означает «почти один ATR направленного хода за 12 ч без
откатов». Когда движение заканчивается, балл падает в течение ближайших 1–3
закрытых 4h-баров, а не через 1–2 дня.

Состояние бота (запущен/остановлен, есть ли позиция, ждёт ли флэт) в балл
**не входит** — раньше из-за него список переставлялся при каждом открытии/
закрытии позиции. Теперь порядок зависит только от рынка.

Это **не сигнал ко входу**. Балл нужен только чтобы упорядочить список и
быстрее заметить спокойные/трендовые символы.

### 27.3. Откуда данные

- API: `GET /api/indicators?symbols=APTUSDT,HYPEUSDT&timeframe=4h`.
  Без `symbols` отдаёт все символы из таблицы `bots`.
- Считается по публичным klines Binance Futures: ATR(14) по Wilder,
  EMA20 по close. Кэш ~2 минуты, запросы к Binance разнесены во времени.
- В ответе также `move_pct`, `move_atr`, `move_efficiency` и
  `recommendation_score` — ход за 12 ч (со знаком), ход в ATR, чистота хода
  и итоговый балл. API и авто-режим используют один и тот же балл.
- **Индикаторы для рекомендаций считаются по 4h свечам для всех символов**
  (независимо от рабочего таймфрейма бота), чтобы значения были
  сопоставимы между монетами.
- **Метрики считаются только по закрытым барам.** Binance отдаёт в klines и
  текущую, ещё не закрытую 4h-свечу; её close/high/low меняются каждым тиком.
  Если считать по ней, EMA20/наклон/ATR ползут каждые 2 минуты (кэш), а балл
  и порядок строк в «Рекомендациях» прыгают, хотя таймфрейм 4h. Поэтому
  незакрытый бар отбрасывается (`close_time < now`); `price` при этом остаётся
  живым. Ошибки Binance кэшируются на 30 секунд, чтобы при сбое REST балл не
  скакал к «нет данных» и обратно.
- Код: `artifacts/api-server/src/lib/marketIndicators.ts` и
  `artifacts/api-server/src/routes/indicators.ts`;
  UI: `artifacts/dashboard/src/RecommendationsTab.tsx` и `Dashboard.tsx`.

Проверка:

```bash
curl -s "http://127.0.0.1:5001/api/indicators?symbols=APTUSDT,HYPEUSDT&timeframe=4h"
```

После правок API нужно перезапустить **только** контейнер API:

```bash
sudo docker restart replit_scalper-api-live
```

Дашборд (Vite) подхватывает изменения сам. Перезапуск контейнера API
**останавливает дочерние процессы live-ботов** (они запущены из API). После
старта API пытается поднять их автоматически (`autoRestartBots`), но надёжнее
проверить список RUNNING в LIVE и запустить недостающих кнопкой Start или
`POST /api/bots/start-staggered`.
### 27.4. Ограничения

- ATR-режим относительный: «LOW» у одного символа и «LOW» у другого — это
  разные абсолютные волатильности.
- В балле пока нет исторических deep%/stale% и PnL по символу — их можно
  добавить позже, когда появится стабильная метрика.
- Глобальный ATR-порог по истории не подтвердился, поэтому никаких
  автоматических запретов/разрешений на торговлю по ATR нет.


## 28. Единственный лимит в торговле — просадка одной позиции (08.12.2026)

**Принцип.** Единственное ограничение в торговле — «Max убыток по позиции, %»
(`max_position_loss_pct`, сейчас 30% в live, 20% в testnet), задаваемое в дашборде.
Оно применяется ботом через `bot/cum_loss_cap.py` (реализованный + нереализованный
PnL цикла против реф-депозита). Все остальные ограничения размера/нотионала убраны.

**Что убрано из `bot/order_manager.py`.**
- `_notional_cap_usd()` — ограничивал по конфиг-капу, % от equity, доступной марже×плечо и биржевому брекету.
- `_x2_hard_cap_usd()` — жёсткий потолок нетто для x2-режима (маржа + брекет).
- `_get_symbol_notional_cap()`, `_get_available_margin()`, `_extract_notional_cap()` — удалены.
- Поля `max_position_notional_usd` и `max_position_pct_equity` удалены из `Config` (bot/config.py)
  и из `HOT_RELOAD_FIELDS`. В конфигах все 106 файлов имеют `max_position_notional_usd: 0`.
- В `_open_reverse_position_chain` и `_open_position` не осталось никакого капинга нотионала.
  Остаётся только биржевой `MIN_NOTIONAL` (флор — ногу нельзя сделать меньше минимума,
  иначе не защитить и не закрыть).

**Что убрано из API/дашборда.**
- `max_positions` и `max_positions_with_expired` по умолчанию = 0 (без лимита количества позиций).
- Дневной лимит убытка (`total_loss_pct`, `daily_loss_limit_usd`) уже отключён
  (`DAILY_LOSS_ENABLED=false` в `.env.live`); поле «Дневной убыток, %» убрано из карточек ботов.
- Поля «Потолок нотионала $» / «Потолок % equity» убраны из модального окна конфига бота.
- `checkMaxDrawdown()` в API — no-op (закрытие по убытку делает только бот через cum-loss cap).

**Что осталось.**
- `max_position_loss_pct` (из `data/global_limits_<env>.json`, правится в дашборде
  через `POST /api/trading/global-limits`, применяется без рестарта, кэш 5с) — единственный
  порог убытка позиции/цикла.
- `MIN_NOTIONAL` биржи — снизу, чтобы позицию можно было защитить TP и закрыть рынком.
- `max_position_loss_pct=30` (live) / `20` (testnet) — читается ботом из файла лимитов.

**Тесты.**
- `bot/tests/test_reverse_min_notional_floor.py::test_notional_cap_limits_net_position_not_order` —
  проверяет, что размер ордера = целевое нетто − текущее нетто без любого капа.
- `bot/tests/test_chain_x2.py::test_position_not_capped_by_config` — x2-удвоение не режется конфиг-капом.
- В live-контейнере: все тесты проходят индивидуально.

**Проверка на STRK.** После перезапуска состояние восстановлено (LONG 150 @
0.05472, SL 0.05127264, TP 0.07379), heartbeat идёт. В `strk_diag.log` не должно
быть сообщений про capping нотионала.

## 29. Режим удвоения позиции chain_mode="fee_addon_x2" (опционально) (08.12.2026)

**Принцип.** Режим `fee_addon_x2` — экспериментальная стратегия реверс-цепочки, в
которой **с 5-й ноги** итоговая позиция удваивается:
`|S_total_{k+1}| = 2 × |S_total_k|`. Ордер при этом `q = S_total_{k+1} − N`, т.е.
он закрывает старую ногу и открывает новую, поэтому объём ордера больше итоговой
позиции. Конфиг-кап `max_position_notional_usd` не применяется
(и не существует вообще — удалён из кода).

**Первые четыре ноги — обычные.** Ноги 1–4 (вход и первые reverse-развороты)
работают точно как в `chain_mode: off`: обычный SL/TP (ATR или пресет), обычный
частичный `tp1_close_pct`, обычный unified-сайзинг по накопленному убытку и
комиссиям. Формула удвоения включается только с 5-й ноги (в коде `step >= 4`),
поэтому «разгон» начинается не сразу, а когда цепочка дошла до 5-й ноги.

**Включение.** На карточке каждого бота в дашборде появился селект `chain_mode`:
- `off` — обычная логика (по умолчанию).
- `fee_addon_x2 (2×)` — удвоение позиции на каждом шаге реверс-цепочки.

Режим включается отдельно для каждой монеты, в том числе для тех, у которых
уже открыта позиция (горячая перезагрузка через hot reload, без рестарта бота).

**После закрытия цикла x2 выключается сам.** Как только позиция полностью
закрылась и бот стал флэт, `chain_mode` автоматически возвращается в `off` —
в памяти бота, в `config_*.yaml` и в БД (дашборд сразу показывает `off`).
Срабатывает при любом закрытии цикла (TP, cum-loss cap, принудительное), в том
числе если до 5-й ноги дело не дошло. То есть x2 — разовый режим: чтобы
повторить, его нужно включить снова. Это защита от «забытого» x2, который после
рестарта снова начал бы удваивать позиции.

На вкладке **LIVE** у каждого бота (в карточке и в строке таблицы) есть кнопка
**Save**: она отправляет `trade_mode`, `chain_mode`, маржу ($ и % от свободного
депозита), протухание и слот одним запросом. Одиночные кнопки `set` рядом с
полями по-прежнему применяют только своё поле.
В строке бота в десктоп-таблице отображается значок `2x` когда режим включён;
в мобильной карточке — жёлтый бейдж `2x` рядом со статусом.

**Параметры режима x2:**
- Глубина цепочки **не ограничена** (ключи `chain_max_depth`/`reverse_chain_max` удалены и игнорируются).
- `chain_addon_per_10usd` — надбавка к цели TP в % от нотионала позиции (тип. 0.02 → 0.2%).
- `taker_fee_pct`, `maker_fee_pct` — комиссии, закладываются в расчёт TP.

**Тесты:**
- `bot/tests/test_chain_x2.py` — проверяет, что x2 включается только с 5-й ноги,
  что первые ноги используют обычные SL/TP и сайзинг, размеры x2-позиций
  (удвоение без конфиг-капа), TP с комиссиями и addon, авто-сброс режима
  (память + YAML), отсутствие лимита глубины.
- `bot/tests/test_chain_off_parity_main.py` — остальные символы (chain_mode=off) не затронуты.

**Важно.** Режим x2 увеличивает размер позиции экспоненциально (8 → 16 → 32 → …).
Единственный ограничитель убытка — `max_position_loss_pct` (cum-loss cap),
который закрывает цикл при достижении просадки позиции. Использовать x2 только
для монет, где это обосновано стратегически.

## 30. Глобальный режим «Ручной / Авто» (11.12.2026)

> **Актуально с 21.12.2026.** Источник решений авто-режима — снимок
> trend-модуля (`services/trend`, раздел 33): внутридневной тренд 4h и
> вероятность разворота. Старый рейтинг 95–100 больше не используется, а
> `stop_source="auto_rating"` остаётся только для совместимости уже
> записанных значений. Ниже — описание переключателя и актуальные правила;
> история рейтингового механизма — в разделе 27.2.

Вверху дашборда появился большой переключатель **Ручной / Авто**. У LIVE и
TESTNET он свой: это разные API-контейнеры, разные БД и разные файлы состояния,
поэтому переключатель в одном окружении не влияет на другое.

**Ручной (по умолчанию).** Всё как раньше: боты запускаются и останавливаются
только кнопками в дашборде. Никакой автоматики. Trend-модуль в ручном режиме
только показывает данные на вкладке «Тренд».

**Авто.** Оркестратор работает на сервере (не в браузере) и раз в минуту
сверяет снимок trend-модуля (`data/trend_<env>.json`, основной блок по
закрытым 4h-свечам; `early`/`preliminary=true` в авто-решениях не участвует)
с флотом:

- бот запускается, если `recommendation` = `TREND_LONG`/`TREND_SHORT`,
  `trend` = `STRONG_UP`/`STRONG_DOWN` (направления согласованы),
  `|trend_score| >= 50`, `trend_strength >= 40`, `reversal_probability < 60`
  (пороги и списки — `services/trend/config.json → auto_mode`);
- работающий бот мягко останавливается (`stop_source="auto_trend"`), если
  `trend=FLAT`, `recommendation=NO_TRADE`/`WATCH_REVERSAL`, `|trend_score| < 20`
  или `reversal_probability >= 60`: новые входы запрещены, текущая позиция
  доводится до флэта по своей логике (TP/SL/reverse), затем процесс выходит;
- когда тренд возвращается в разрешённое правило, мягко остановленный бот
  снова запускается автоматически;
- мягкая остановка ждёт флэта сколько угодно — позиция силой не закрывается.

**Недоступный/устаревший снимок.** Если файла нет, `status != "ok"` или
`updated_at` старше `snapshot_max_age_sec` (1800 с), новые старты и мягкие
остановки не выполняются. Восстановление ботов с открытыми позициями при этом
сохраняется, чтобы позиции не остались без управления.

**Ручная остановка — приоритет.** Кнопки Stop/Kill и Stop all помечают бота
`stop_source="manual"`. Авто-режим таких ботов не поднимает никогда (даже если
тренд стал сильным), пока оператор сам не нажмёт Start. Остановка автоматикой
помечается `stop_source="auto_trend"` (старое значение `auto_rating` тоже
распознаётся) — только её авто-режим может отменить своим запуском.
Переключение Ручной/Авто флаг ручной остановки не снимает.

**Ограничения и безопасность.**
- Live-авто не поднимает ботов, пока взведён дневной kill-switch
  (`total_loss_pct`), — до смены торгового дня по Киеву.
- За один проход запускается не больше 3 ботов (настраивается
  `AUTO_MODE_MAX_STARTS_PER_TICK`), между запусками пауза 10 с
  (`AUTO_MODE_START_DELAY_MS`), чтобы не устраивать всплеск REST-веса Binance.
  Первыми восстанавливаются боты с открытыми позициями.
- Основной блок считается только по закрытым 4h-свечам: внутри одной свечи
  решение не прыгает (меняется только `early` для отображения).
- Запускаются только tradable-боты; вручную остановленные, `relay_only` и
  `armed=0` не трогаются.

**Где хранится.** `data/auto_mode_live.json` и `data/auto_mode_testnet.json`
(в контейнере — `/app/data/...`). Если файла нет или он битый, режим считается
ручным — безопасный дефолт. Источник решений — `data/trend_live.json` /
`data/trend_testnet.json` (пишет отдельный trend-сервис).

**API и код.**
- `GET /api/mode` — текущий режим, время последней проверки и что она сделала.
- `POST /api/mode {"mode":"auto"|"manual"}` — переключение; при включении авто
  первый проход запускается сразу, не дожидаясь минутного таймера.
- `GET /api/trend` — снимок trend-модуля, свежесть и причины недоступности.
- Оркестратор: `artifacts/api-server/src/lib/autoMode.ts` и правила чтения
  снимка `artifacts/api-server/src/lib/trendDecision.ts`; роуты:
  `artifacts/api-server/src/routes/mode.ts`, `routes/trend.ts`; тик раз в 60 с —
  `artifacts/api-server/src/index.ts`.
- Переключатель и вкладка «Тренд»: `artifacts/dashboard/src/Dashboard.tsx`,
  `artifacts/dashboard/src/TrendTab.tsx`; запросы —
  `artifacts/dashboard/src/hooks/useApi.ts`.
- Колонка `bots.stop_source` добавляется автоматической миграцией при старте API.

**Проверка.**

```bash
curl -s http://127.0.0.1:5001/api/mode
curl -s http://127.0.0.1:5001/api/trend | head -c 600
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"mode":"manual"}' http://127.0.0.1:5001/api/mode
```

`last_tick_at` обновляется раз в минуту, `last_action` показывает, что сделал
последний проход: `no changes`, `start BTCUSDT (TREND_LONG LONG trend=STRONG_UP ...)`
или `no changes (trend snapshot unusable: ...)`.


---

## 31. Лимит глубины reverse-цепочки и надёжный cum-loss cap (19.12.2026)

**Проблема.** Разбор сделки ZROUSDT #68206 и 30 дней live-статистики показал:
цепочки глубины 1–4 в сумме дают +$134.8, а глубины 5+ — −$135.6 (4.8% сделок
съедают весь профит). Главный источник убытка — `REVERSE_CUM_LOSS_CAP` (28 сделок,
−$111.42). Причина пропусков cap: во время `-429` баланс не читался
(`[REVERSE] cum-loss cap check skipped | symbol=ZROUSDT balance invalid: 0.0`),
и единственный ограничитель риска отключался именно в момент резкого движения.

**Что сделано.**
1. **Лимит глубины цепочки `max_chain_legs` (default 4 ноги = 3 реверса).**
   - `bot/config.py`: поле `Config.max_chain_legs: int = 4`, функция
     `max_chain_legs(cfg)` (env `MAX_CHAIN_LEGS` перекрывает), `chain_max_steps(cfg)`
     возвращает `legs − 1` шагов. `<= 0` ног → `-1` = без лимита; `1` нога → `0`
     шагов (валидный лимит «реверсов нет»).
   - `bot/main.py`: при достижении лимита новая нога не открывается ни в одной из
     трёх точек (TP1-ветка, виртуальный SL, биржевой backstop) — цикл закрывается
     рынком с причиной `REVERSE_CHAIN_STOP`. Старые ключи `reverse_chain_max` и
     `chain_max_depth` по-прежнему игнорируются.
2. **Cum-loss cap не пропускается при сбое баланса.**
   - `bot/cum_loss_cap.py`: в режиме `ref_mode="current"` успешный положительный
     баланс запоминается (`_last_ref`, `_last_ref_ts`); при исключении или
     `balance <= 0` берётся последний известный баланс, если он не старше
     `balance_stale_max_sec` (env `CUM_CAP_BALANCE_STALE_SEC`, default 3600 с).
     Запись переживает `reset()` (это свойство счёта, не цикла).

**Симуляция (30 дней, 2330 цепочек, `bot_live.db` + `trade_legs`).** Модель:
доля накопленного убытка к ноге D пропорциональна `(2^D−1)/(2^N−1)` (размер ноги
растёт примерно вдвое), для восстановившихся цепочек — стоимость усечения
`−1.1% × объём первых D ног` + комиссия.

| Ограничение | Итог 30д | Δ к текущему |
|---|---:|---:|
| без лимита (было) | −$0.70 | — |
| 3 ноги | +$68.24 | +$68.94 |
| **4 ноги (выбрано)** | **+$74.49** | **+$75.19** |
| 5 ног | +$57.43 | +$58.13 |

Чувствительность к ставке убытка на ногу (0.55–2.2%): при лимите 4 ноги итог
+$55…+$89. Глубина 1–2 ноги хуже (режется слишком много восстановлений).

**Тесты.** `bot/tests/test_chain_x2.py` (обновлены ожидания `chain_max_steps`),
`bot/tests/test_chain_off_parity_main.py` (ожидание `== 3`),
`bot/tests/test_cum_loss_cap.py` (fallback последнего баланса, истечение TTL,
сохранение после `reset`), `bot/tests/test_chain_depth_cap.py` (ноги→шаги,
env `MAX_CHAIN_LEGS`, предикаты main).

---

## 32. Продолжение цепочки после backstop из reconciler (21.12.2026)

**Проблема (OPUSDT #68576, 20.12.2026).** Вторая нога (LONG 101.2 @ 0.06115) была
закрыта биржевым backstop в 20:56:21. Свечной `POSITION_SYNC` умеет после такого
backstop открывать следующую ногу цепочки, но проверяет позицию только на закрытии
5m-свечи (и только при `candle_count % 12 == 0`). Фоновый `_flat_position_reconciler`
опрашивает биржу раз в 60 с, в 20:56:53 увидел флэт и просто финализировал сделку
как `REVERSE_BACKSTOP`, очистив трекер. Третья нога не открылась, хотя лимит
глубины (2 из 4 ног) и cum-loss cap это разрешали.

**Что сделано.**
1. **Общий помощник `_open_chain_leg_after_backstop`** (`bot/main.py`): проверяет
   лимит глубины и cum-loss cap, открывает следующую ногу рынком
   (`open_reverse_position`, `N=0`, весь net цикла в `net_realized`), переводит
   трекер и ту же строку `trades` на новую ногу (`update_open_trade`) и выставляет
   ей биржевой backstop (от виртуального SL, как в SL-ветке). Его используют оба
   пути — свечной `POSITION_SYNC` и reconciler (в свечном пути заодно появился
   backstop для новой ноги, которого раньше не было).
2. **Reconciler продолжает цепочку.** Перед stale-закрытием причина определяется
   через `_classify_stale_close_reason`; если это `REVERSE_BACKSTOP` на
   реверс-ноге — `_reconciler_close_and_continue_after_backstop` закрывает ногу
   через `apply_hit_async("SL", ..., closed_by="backstop")` и вызывает общий
   помощник. Цепочка продолжается на том же `trade_id`; если ногу открыть нельзя
   (лимит глубины / cum-loss cap / сайзинг) — сделка остаётся закрытой с
   `REVERSE_BACKSTOP` (при лимите глубины в лог пишется `REVERSE_CHAIN_STOP`).
3. **Осиротевшие открытые строки** по тому же символу (без позиции на бирже)
   закрываются как `stale_close` с `pnl=0`, чтобы не дублировать в них PnL цикла.

**Тесты.** `bot/tests/test_reconciler_backstop_chain.py`: открытие следующей ноги
после backstop (live/paper), лимит глубины, cum-loss cap, отказ сайзинга,
reconciler-обёртка (закрытие ноги + продолжение, лимит глубины, ошибка открытия).
Полный прогон: 344 passed, 3 известных падения в `test_dust_offset.py`.

---

## 33. Trend-модуль: внутридневной тренд и вероятность разворота (21.12.2026)

Отдельный **read-only** сервис `services/trend/` (подробности —
`services/trend/README.md`). Считает внутридневной тренд и вероятность
разворота по символам из таблицы `bots` и пишет атомарный снимок
`data/trend_<env>.json`; JSONL решений — `logs/trend_decisions_<env>.jsonl`.
Ничего не торгует и не меняет БД/позиции/ботов.

**Выход по каждому символу** (внутри `symbols` снимка):
`symbol, time, trend, trend_score (-100..100), trend_strength (0..100),
reversal_probability (0..100), reversal_direction, preliminary, signals[],
recommendation, meta` и вложенный `early`.

- **Основной блок** — только закрытые 4h-свечи (`preliminary=false`):
  `trend` = `STRONG_UP`/`WEAK_UP`/`STRONG_DOWN`/`WEAK_DOWN`/`FLAT`,
  `recommendation` = `TREND_LONG`/`TREND_SHORT`/`WATCH_REVERSAL`/`NO_TRADE`.
- **Ранний блок `early`** — незакрытая 4h с подтверждением 1h/15m
  (`preliminary=true`); используется только для отображения, авто-режим его
  не использует.
- Все веса и пороги — в `services/trend/config.json`
  (`weights.trend` в сумме 100: EMA stack 20, slope 10, структура 15,
  VWAP 10, ADX 25, OI 8, CVD 7, объём 5; `weights.reversal` — сумма признаков
  разворота; `thresholds`, `auto_mode`).

**Данные.** Только публичные Binance USDⓈ-M Futures, текущие (без истории в
БД/бэктеста): REST klines 300 на старте для 4h/1h/15m, WS combined streams
`<symbol>@kline_4h|1h|15m` с реконнектом и REST-ресинком после подключения;
`/futures/data/openInterestHist`, `globalLongShortAccountRatio`,
`topLongShortAccountRatio`, `takerlongshortRatio` (`period=1h`/`4h`,
`limit=30`), `/fapi/v1/premiumIndex`, `/fapi/v1/fundingRate?limit=30`.
Дневные VWAP и CVD — с 00:00 UTC (CVD по taker buy volume).

**Вселенная.** `SELECT DISTINCT symbol FROM bots` из SQLite в режиме
read-only (`data/bot_live.db` / `data/bot.db`). Опрос раз в 60 с: новые
строки в `bots` подхватываются без рестарта (символ прогревается и попадает
в снимок), удалённые — убираются. Ошибка чтения БД или пустая вселенная не
завершают сервис — причина попадает в снимок (`universe_error`/`errors`/
`global_errors`).

**Авто-режим** (см. раздел 30) читает этот же снимок через
`artifacts/api-server/src/lib/trendDecision.ts`:
- старт: `recommendation` `TREND_LONG`/`TREND_SHORT` + `trend`
  `STRONG_UP`/`STRONG_DOWN`, направления согласованы, `|trend_score| >= 50`,
  `trend_strength >= 40`, `reversal_probability < 60` (пороги из
  `config.json → auto_mode`, дублируются в снимок);
- мягкий стоп (`stop_source="auto_trend"`): `FLAT`/`NO_TRADE`/
  `WATCH_REVERSAL`, `|trend_score| < 20` или `reversal_probability >= 60`;
- нет снимка / он устарел (старше `snapshot_max_age_sec=1800` c) / `status !=
  "ok"` / чужой `env` → старты и стопы пропускаются, восстановление ботов с
  открытыми позициями сохраняется;
- ручная остановка (`stop_source="manual"`) приоритетна; лимит 3 старта/тик и
  пауза 10 с сохранены.

**Лимиты Binance.** Запросы идут через общий с ботами `AccountGate`
(`bot/binance_gate.py`, файлы `bot/data/binance_gate_<env>.json.*`) и
собственный лимитер: `max_weight_per_min=600`, `hard_weight_limit=1500`,
concurrency 4, stagger 0.05 с, до 3 повторов; `-1003/429/418` — ожидание
снятия бана без долбёжки (бан пишется в общий gate), `-4400` — локальный
backoff. Без API-ключей.

**API и дашборд.**
- `GET /api/trend` — снимок плюс `available`, `usable`, `stale`, `age_sec`,
  `max_age_sec`, `unavailable_reason`, `auto_mode`.
- Вкладка дашборда **«Тренд»** (`artifacts/dashboard/src/TrendTab.tsx`) —
  только отображение (статус/свежесть/ошибки/warming, сводка, фильтры,
  сортировки, preview авто-старт/стоп, таблица с `signals`, `meta`, `early`).
- В ручном режиме модуль ничего не запускает/не останавливает.

**Запуск.** Отдельный `docker-compose.trend.yml` (образ
`replit_scalper-api`, сервисы `trend-live` и `trend-testnet`, healthcheck по
свежести/`status=ok`/`env`; не входит в основной compose и не затрагивает
`api-*`/`dashboard-*`):

```bash
sudo docker compose -f docker-compose.trend.yml up -d trend-live
sudo docker compose -f docker-compose.trend.yml logs -f trend-live
sudo docker compose -f docker-compose.trend.yml down
```

Разовый smoke без WS: `docker compose -f docker-compose.trend.yml run --rm
trend-live python3 -m services.trend.app --once --symbols BTCUSDT,ETHUSDT`
(для изолированной проверки переопределить `TREND_SNAPSHOT_PATH`/
`TREND_DECISIONS_LOG`/`TREND_LOCK_PATH`/`TREND_GATE_PATH`/`TREND_LOG_DIR`).

**Тесты.**
- `python3 -m unittest services.trend.tests.test_trend -v` — 20 тестов ядра и
  сервиса (без сети).
- `artifacts/api-server/test/trendDecision.test.ts` — 12 тестов чтения
  снимка и правил авто-режима (запуск через `tsx --test` в контейнере
  `replit_scalper-api`).

**Проверено 21.12.2026.** Smoke `--once` по 66 символам live: 66/66 ready,
793 REST-запроса, 0 ошибок, ~80 с; снимок `status=ok` (31 `WEAK_DOWN`,
11 `STRONG_DOWN`, 4 `WEAK_UP`, 2 `STRONG_UP`, 18 `FLAT`). Контейнерный
preflight `python3 -m services.trend.app --once --symbols BTCUSDT,ETHUSDT`,
healthcheck на свежем/устаревшем/чужом снимке, `GET /api/trend` на реальном
снимке (66 символов, `usable=true`, правила старта/стопа считаются) и
production-сборка дашборда (`vite build`) прошли.
