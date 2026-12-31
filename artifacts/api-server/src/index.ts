// Загружаем переменные из корневого .env если они не заданы
function loadRootEnv() {
  const rootEnvPath = path.resolve(__dirname, "../../../.env");
  try {
    if (fs.existsSync(rootEnvPath)) {
      const content = fs.readFileSync(rootEnvPath, "utf8");
      for (const line of content.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith("#")) continue;
        const [key, ...rest] = trimmed.split("=");
        if (!key || rest.length === 0) continue;
        const value = rest.join("=").trim();
        if (!process.env[key]) {
          process.env[key] = value;
        }
      }
      logger.info("Loaded env from root .env");
    }
  } catch (e) {
    logger.warn({ err: e }, "Could not load root .env");
  }
}

import "./env";
import app from "./app";
import { logger } from "./lib/logger";
import { db, botsTable } from "@workspace/db";
import { eq, sql } from "drizzle-orm";
import { exec } from "child_process";
import { promisify } from "util";
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import { reloadConfigsFromYaml, reconcileBotRunningStates, restartDesiredBots, tryFindAllBotPids } from "./routes/bots";
import { recoverStaleChains } from "./routes/recovery";
import { autoModeTick, getAutoMode } from "./lib/autoMode";
import { startGridEngine } from "./grid-engine";
import { configPath, assertEnvMatchesExchange, BOT_DIR, lockPrefix } from "./botPaths";
import { checkDailyLossLimit, checkDayRollover } from "./routes/live";
import { syncBinanceTime } from "./grid-orders-lib";
import { cleanupStaleGateFiles } from "./lib/banFiles";
import { GATE_DIR, GATE_PREFIX } from "./lib/binanceBan";
import { startBanMonitor } from "./lib/banMonitor";
import { startManualOrderSweep } from "./lib/manualOrders";

const execAsync = promisify(exec);
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

loadRootEnv();
assertEnvMatchesExchange();

// Очистка мусора от завершённых процессов: gate-файлы Binance старше 24ч.
// Живые процессы обновляют свой файл каждую секунду, поэтому старый файл —
// мусор. Без очистки файл с ban_until_ms > 0 мог бы заблокировать весь флот
// после рестарта (агрегация по максимуму ban_until_ms по всем <prefix>.*).
try {
  const removed = cleanupStaleGateFiles(GATE_DIR, GATE_PREFIX, 24);
  if (removed) logger.info("[GATE] cleaned %d stale gate files", removed);
} catch {
  /* не критично: чтение gate продолжает работать без очистки */
}

// Очистка lock-файлов ботов при СТАРТЕ КОНТЕЙНЕРА.
//
// Боты запускаются внутри контейнера и пишут туда свой PID (namespace
// контейнера). После docker restart namespace обнуляется: старые lock-файлы
// содержат PID'а прошлого контейнера, который в новом может принадлежать
// ДРУГОМУ живому процессу — бот при старте думает, что он уже запущен, и
// падает с «Another bot instance already running».
//
// Очищаем только lock-файлы, у которых PID не принадлежит живущему боту.
// Проверяем через /proc/<pid>/cmdline: живой бот содержит "main.py" и имя
// конфига. Так мы не тронем локи работающих ботов при обычном рестарте API
// внутри контейнера, но уберём мусор от прошлого контейнера, где PID'ы
// переиспользовались другими процессами.
try {
  const prefix = lockPrefix();
  let removed = 0;
  for (const name of fs.readdirSync(BOT_DIR)) {
    if (!name.startsWith(prefix)) continue;
    let alive = false;
    try {
      const pid = Number(fs.readFileSync(path.join(BOT_DIR, name), "utf8").trim());
      if (Number.isFinite(pid) && pid > 0) {
        const cmdline = fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").replace(/\0/g, " ");
        alive = cmdline.includes("main.py") && cmdline.includes("configs/");
      }
    } catch {
      alive = false; // процесс не найден — лок мёртвый
    }
    if (alive) continue;
    try {
      fs.unlinkSync(path.join(BOT_DIR, name));
      removed++;
    } catch {
      /* файл уже удалён — ок */
    }
  }
  if (removed) logger.info("[LOCK] cleaned %d stale bot lock files", removed);
} catch {
  /* не критично: боты сами удалят битые локи при захвате */
}

// Идемпотентная миграция схемы для уже существующих БД: новая колонка сайзинга
// (% свободного депозита). Должна выполниться ДО первого SELECT по botsTable,
// иначе drizzle обратится к несуществующей колонке.
try {
  await db.run(sql`ALTER TABLE bots ADD COLUMN position_size_pct REAL NOT NULL DEFAULT 1`);
  logger.info("Added column bots.position_size_pct");
} catch {
  /* колонка уже есть */
}
// Причина завершения reverse-цикла (chain_tp/chain_failed/…) — для разбора сделок.
try {
  await db.run(sql`ALTER TABLE trades ADD COLUMN cycle_close_reason TEXT`);
  logger.info("Added column trades.cycle_close_reason");
} catch {
  /* колонка уже есть */
}
// Кто остановил бота: manual | auto_rating | auto_trend. Нужна авто-режиму,
// чтобы ручная остановка имела приоритет и не отменялась автоматическим запуском.
try {
  await db.run(sql`ALTER TABLE bots ADD COLUMN stop_source TEXT`);
  logger.info("Added column bots.stop_source");
} catch {
  /* колонка уже есть */
}

/**
 * Помечает is_running=0 у ботов, чей процесс не найден, и возвращает список
 * таких символов — их затем пытается поднять autoRestartBots(). Возврат списка
 * (а не просто сброс) нужен, чтобы отличить "бот был запущен и его надо
 * вернуть" от "бот и так стоял".
 */
async function resetStaleRunningBots(): Promise<string[]> {
const staleSymbols: string[] = [];
  try {
    // ОДИН перебор процессов на весь проход. Раньше PowerShell запускался
    // ВНУТРИ цикла — по одному разу на каждого бота, т.е. O(n) вызовов
    // Get-CimInstance (≈4с на бота → минуты простоя на старте API).
    const aliveMap = await tryFindAllBotPids();
    if (aliveMap === null) {
      logger.warn("Could not enumerate bot processes — skipping stale reset");
      return staleSymbols;
    }
    const bots = await db.select().from(botsTable);
    for (const bot of bots) {
      if (!bot.is_running) continue;
      const isAlive = aliveMap.has(bot.symbol.toUpperCase());
      if (!isAlive) {
        if (bot.stop_requested) {
          // Пока бот доводил мягкую остановку, процесс умер (чаще всего —
          // вместе с api-server). Считаем остановку выполненной: НЕ поднимаем
          // бота обратно и снимаем флаг, иначе остановка молча отменяется и бот
          // снова начинает торговать.
          await db.update(botsTable)
            .set({
              is_running: false,
              stop_requested: false,
              stop_reason: bot.stop_reason || "graceful_stop_process_exited",
              updated_at: new Date().toISOString(),
            })
            .where(eq(botsTable.symbol, bot.symbol));
          logger.info({ symbol: bot.symbol }, "Graceful stop completed after process exit — not auto-restarting");
          continue;
        }
        await db.update(botsTable)
          .set({ is_running: false, updated_at: new Date().toISOString() })
          .where(eq(botsTable.symbol, bot.symbol));
        logger.info({ symbol: bot.symbol }, "Reset stale bot status to stopped");
        staleSymbols.push(bot.symbol);
      }
    }
  } catch (e) {
    logger.warn({ err: e }, "Could not reset stale bot statuses");
  }
  return staleSymbols;
}

const rawPort = process.env["PORT"];

if (!rawPort) {
  throw new Error(
    "PORT environment variable is required but was not provided.",
  );
}

const port = Number(rawPort);

if (Number.isNaN(port) || port <= 0) {
  throw new Error(`Invalid PORT value: "${rawPort}"`);
}

// При старте: сброс "мёртвых" is_running -> подтягиваем конфиги из YAML ->
// только затем слушаем порт. Ботов на старте не поднимаем: в ручном режиме
// запускает только оператор, в авто — рейтинговый тик (autoModeTick) и
// восстановление открытых позиций, чтобы рестарт не поднял весь флот разом.
let stopGridEngine: (() => void) | null = null;
let stopBanMonitor: (() => void) | null = null;
resetStaleRunningBots()
  .then(() => reloadConfigsFromYaml())
  .then(() => {
    app.listen(port, (err) => {
      if (err) {
        logger.error({ err }, "Error listening on port");
        process.exit(1);
      }
      logger.info({ port }, "Server listening");
      stopGridEngine = startGridEngine();
      // Авто-отмена простых ручных заявок по времени (env MANUAL_ORDER_TTL_SEC).
      startManualOrderSweep();
      // Мониторинг бана Binance: одно Telegram-уведомление на каждый новый ban_until_ms.
      // Без TELEGRAM_BOT_TOKEN событие пишется в data/binance_ban_events_<env>.log.
      stopBanMonitor = startBanMonitor();
      // Дневной лимит убытка (только live) — проверяем раз в минуту.
      // Тот же тик снимает дневной стоп на смене дня по Киеву и поднимает ботов.
      void checkDayRollover();
      setInterval(() => { void checkDailyLossLimit(); }, 60_000);
      // Лимит просадки позиции убран из API: единственный ограничитель —
      // глобальный max_position_loss_pct, который применяет сам бот
      // (bot/cum_loss_cap.py). Интервал не нужен, чтобы не плодить второй порог.
      // Синк часов с Binance (иначе подписанные запросы падают с -1021).
      void syncBinanceTime();
      setInterval(() => { void syncBinanceTime(); }, 300_000);
      // Сверяем is_running с реальными процессами ботов, чтобы дашборд всегда
      // показывал актуальный статус и давал нажать Start после падения/самостопа,
      // даже если событие exit процесса было потеряно.
      setInterval(() => { void reconcileBotRunningStates(); }, 30_000);
      // Периодический авто-рестарт упавших ботов (desiredRunning) — только в
      // авто-режиме. В ручном режиме ботов запускает только оператор.
      setInterval(() => {
        if (getAutoMode().mode === "auto") void restartDesiredBots();
      }, 30_000);
      // Глобальный авто-режим (Ручной/Авто): раз в минуту сверяет trend-снимок
      // (services/trend) с флотом. В ручном режиме тик сразу выходит, ничего
      // не делает. При отсутствии/устаревании снимка старты/стопы пропускаются.
      setInterval(() => { void autoModeTick(); }, 60_000);
      void autoModeTick();
    });
  });

// Останавливаем таймер grid-движка при завершении процесса.
function shutdown(signal: string): void {
  logger.info({ signal }, "Shutting down");
  if (stopGridEngine) stopGridEngine();
  if (stopBanMonitor) stopBanMonitor();
  process.exit(0);
}
process.on("SIGINT", () => shutdown("SIGINT"));
process.on("SIGTERM", () => shutdown("SIGTERM"));

// Восстанавливаем "зависшие" locked recovery-цепочки: на старте и периодически.
// Если бот-владелец цепочки мёртв (упал между claim и открытием позиции) —
// цепочка возвращается в free, иначе она навсегда остаётся locked и долг
// выпадает из ротации.
recoverStaleChains()
  .then((n) => { if (n > 0) logger.info({ released: n }, "Released stale locked recovery chains at startup"); })
  .catch((e) => logger.warn({ err: e }, "Could not recover stale recovery chains at startup"));

const CHAIN_CLEANUP_INTERVAL_MS = 30 * 60 * 1000; // каждые 30 минут
setInterval(async () => {
  try {
    const released = await recoverStaleChains();
    if (released > 0) logger.info({ released }, "Released stale locked recovery chains (periodic)");
  } catch (e) {
    logger.warn({ err: e }, "Periodic stale recovery chain cleanup failed");
  }
}, CHAIN_CLEANUP_INTERVAL_MS);