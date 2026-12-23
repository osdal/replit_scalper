import fs from "fs";
import path from "path";
import { db, botsTable, tradesTable } from "@workspace/db";
import { sql } from "drizzle-orm";
import { BOT_DIR, BOT_ENV } from "../botPaths";
import { getSymbolIndicators } from "./marketIndicators";
import { logger } from "./logger";
import { cancelPendingManualOrders } from "./manualOrders";
import { requestSoftStop, startBotProcess } from "../routes/bots";
import { isDailyLossTripped } from "../routes/live";

/**
 * Глобальный режим флота: «Ручной» (manual) / «Полуавтоматический» (semi_auto)
 * / «Авто» (auto).
 *
 * Семантика:
 *  • semi_auto — прежний «Ручной»: обычные входы бота по сигналам работают,
 *    автоматика флота (авто-старт/стоп по рейтингу) выключена;
 *  • manual — новый «Ручной»: автоматические входы бота и relay-входы
 *    запрещены, разрешены только явные одноразовые ручные ордера из диалога;
 *  • auto — авто-оркестратор по рейтингу 95–100.
 *
 * Флаг хранится per-env в data/auto_mode_<env>.json. У live и testnet отдельные
 * API-контейнеры (свой BOT_ENV и своя БД), поэтому переключатели независимы.
 * Режим живёт на сервере, а не в браузере: оркестратор работает и с закрытым
 * дашбордом.
 *
 * Правила авто-режима:
 *  • рейтинг 95–100 (свежее движение на 4h: ход за 12 ч в ATR × чистота)
 *    и бот tradable (armed=1, не relay_only) → запускаем;
 *  • работающий бот с рейтингом <95 или без рейтинга → мягкая остановка
 *    (stop_source="auto_rating"), позиция доводится до флэта;
 *  • ручная остановка (stop_source="manual") — приоритет: авто её не отменяет;
 *  • мягко остановленный по рейтингу бот снова стартует, когда рейтинг вернулся;
 *  • при рестарте API флот не поднимается целиком: в ручном режиме стартует
 *    только оператор, в авто — этот тик (по рейтингу), а боты с открытыми
 *    позициями восстанавливаются по одному в приоритете, чтобы позиции не
 *    остались без управления;
 *  • старты за тик ограничены AUTO_MODE_MAX_STARTS_PER_TICK (по умолчанию 3)
 *    и разносятся AUTO_MODE_START_DELAY_MS (по умолчанию 10 с).
 */

export type AutoMode = "semi_auto" | "manual" | "auto";

// Версия схемы файла состояния. v1 (без schema_version) хранил старый
// «Ручной» как mode="manual" — при чтении он мигрирует в semi_auto, чтобы
// обновление не включило внезапно новый запретительный manual.
export const AUTO_MODE_SCHEMA_VERSION = 2;

export interface AutoModeState {
  mode: AutoMode;
  schema_version: number;
  updated_at: string;
  last_tick_at?: string;
  last_action?: string;
}

const MODE_FILE = path.resolve(BOT_DIR, "..", "data", `auto_mode_${BOT_ENV}.json`);

export function autoModeFile(): string {
  return MODE_FILE;
}

function normalizeMode(rawMode: unknown, schemaVersion: unknown): AutoMode {
  const mode = String(rawMode ?? "").trim().toLowerCase();
  if (mode === "auto") return "auto";
  if (mode === "semi_auto") return "semi_auto";
  if (mode === "manual") {
    // Старый файл без schema_version: mode="manual" означал прежний ручной
    // (ныне semi_auto). Новый manual пишется только с schema_version >= 2.
    return Number(schemaVersion) >= AUTO_MODE_SCHEMA_VERSION ? "manual" : "semi_auto";
  }
  return "semi_auto";
}

export function getAutoMode(): AutoModeState {
  try {
    const raw = JSON.parse(fs.readFileSync(MODE_FILE, "utf8")) as Partial<AutoModeState> & {
      schema_version?: unknown;
    };
    const mode = normalizeMode(raw?.mode, raw?.schema_version);
    const state: AutoModeState = {
      mode,
      schema_version: AUTO_MODE_SCHEMA_VERSION,
      updated_at: String(raw?.updated_at ?? ""),
      last_tick_at: raw?.last_tick_at ? String(raw.last_tick_at) : undefined,
      last_action: raw?.last_action ? String(raw.last_action) : undefined,
    };
    // Один раз фиксируем миграцию/версию на диске (только для валидного файла
    // с известным режимом, чтобы не перезаписать битый файл наугад).
    const known = ["auto", "manual", "semi_auto"].includes(
      String(raw?.mode ?? "").trim().toLowerCase(),
    );
    if (known && Number(raw?.schema_version) !== AUTO_MODE_SCHEMA_VERSION) {
      saveAutoMode(state);
    }
    return state;
  } catch {
    // Файла нет / битый JSON → безопасный полуавтоматический режим: обычная
    // торговля бота идёт, автоматика флота не запускается.
    return {
      mode: "semi_auto",
      schema_version: AUTO_MODE_SCHEMA_VERSION,
      updated_at: "",
    };
  }
}

function saveAutoMode(state: AutoModeState): void {
  const dir = path.dirname(MODE_FILE);
  try {
    fs.mkdirSync(dir, { recursive: true });
    const tmp = `${MODE_FILE}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(state, null, 2), "utf8");
    fs.renameSync(tmp, MODE_FILE);
  } catch (e) {
    logger.error({ err: e }, "[auto-mode] failed to persist state");
  }
}

export function setAutoMode(mode: AutoMode): AutoModeState {
  const prev = getAutoMode();
  const next: AutoModeState = {
    ...prev,
    mode: normalizeMode(mode, AUTO_MODE_SCHEMA_VERSION),
    schema_version: AUTO_MODE_SCHEMA_VERSION,
    updated_at: new Date().toISOString(),
  };
  saveAutoMode(next);
  // Уходя из ручного режима, отменяем ещё не исполненные ручные заявки —
  // бот не должен открыть их уже в другом режиме.
  if (next.mode !== "manual") {
    void cancelPendingManualOrders("cancelled: global mode changed").catch((e) => {
      logger.warn({ err: e }, "[auto-mode] failed to cancel pending manual orders");
    });
  }
  logger.info({ mode: next.mode, env: BOT_ENV }, "[auto-mode] mode changed");
  return next;
}

// Балл считает marketIndicators (единый источник для API и дашборда):
// свежесть движения за 12 ч × чистота хода. Наклон EMA20 за 40 ч больше не
// участвует — именно он держал рейтинг 95+ после окончания движения.
const AUTO_MIN_SCORE = 95;
const AUTO_MAX_SCORE = 100;

function intEnv(name: string, fallback: number, min: number, max: number): number {
  const raw = Number(process.env[name]);
  if (!Number.isFinite(raw)) return fallback;
  return Math.max(min, Math.min(max, Math.trunc(raw)));
}

let ticking = false;

/**
 * Один проход авто-оркестратора. Вызывается по таймеру (~60 с) из index.ts и
 * сразу после включения режима. Защищён от наложения: если предыдущий проход
 * ещё считает рейтинги (много символов), новый пропускается.
 */
export async function autoModeTick(): Promise<void> {
  if (ticking) return;
  const state = getAutoMode();
  if (state.mode !== "auto") return;
  // Дневной kill-switch live: не поднимаем ботов, пока лимит не сброшен сменой дня.
  if (BOT_ENV === "live" && isDailyLossTripped()) return;

  ticking = true;
  try {
    const bots = await db.select().from(botsTable);
    if (bots.length === 0) return;

    const running = bots.filter((b) => b.is_running);
    // Кандидаты на авто-запуск: только tradable, не запущенные и НЕ остановленные
    // вручную. stop_requested=true при is_running=false — «мягкая остановка ещё
    // не завершена», тоже не трогаем.
    const candidates = bots.filter((b) =>
      !b.is_running &&
      !b.stop_requested &&
      b.armed === true &&
      b.relay_only !== true &&
      b.stop_source !== "manual",
    );

    const needScore = [...new Set([
      ...running.map((b) => String(b.symbol).toUpperCase()),
      ...candidates.map((b) => String(b.symbol).toUpperCase()),
    ])];
    if (needScore.length === 0) return;

    // Пакетный вызов: внутри ограничение параллелизма (4) и разнос 150 мс, чтобы
    // не устраивать burst по REST Binance. Результат кэшируется на 120 с.
    const indicators = new Map<string, { score: number | null; error?: string | null }>();
    const batchInd = await getSymbolIndicators(needScore, "4h");
    for (const ind of batchInd) {
      const symbol = String(ind.symbol).toUpperCase();
      if (ind.error || ind.recommendation_score == null) {
        indicators.set(symbol, { score: null, error: ind.error ?? "no fresh move" });
      } else {
        indicators.set(symbol, { score: ind.recommendation_score });
      }
    }

    const actions: string[] = [];

    // 1) Мягкая остановка работающих ботов, чей рейтинг ниже 95 или пропал.
    //    Ручную остановку не трогаем (stop_requested уже взведён оператором).
    for (const bot of running) {
      if (bot.stop_requested) continue;
      const symbol = String(bot.symbol).toUpperCase();
      const info = indicators.get(symbol);
      const score = info?.score ?? null;
      if (score == null || score < AUTO_MIN_SCORE) {
        const res = await requestSoftStop(symbol, "auto_rating");
        if (res.ok) {
          actions.push(`stop ${symbol} (score=${score ?? "n/a"})`);
          logger.info({ symbol, score }, "[auto-mode] soft stop: rating below 95");
        }
      }
    }

    // 2) Восстановление ботов с ОТКРЫТОЙ позицией. После рестарта API такие
    //    боты не должны остаться без управления, даже если рейтинг <95: это не
    //    новый вход, а продолжение ведения уже открытой сделки. Низкий рейтинг
    //    обработает шаг 1 на следующем тике (мягкая остановка до флэта).
    const openRows = await db
      .selectDistinct({ symbol: tradesTable.symbol })
      .from(tradesTable)
      .where(sql`is_open = 1 AND status != 'rejected'`);
    const openSymbols = new Set(
      openRows.map((r) => String(r.symbol || "").toUpperCase()).filter(Boolean),
    );
    const botBySymbol = new Map(
      bots.map((b) => [String(b.symbol).toUpperCase(), b] as const),
    );
    const openRecovery = [...openSymbols]
      .filter((symbol) => {
        const b = botBySymbol.get(symbol);
        return !!b && !b.is_running && !b.stop_requested
          && b.armed === true && b.relay_only !== true
          && b.stop_source !== "manual";
      })
      .sort();

    // 3) Авто-запуск tradable-ботов с рейтингом 95–100.
    const toStart = candidates
      .map((b) => {
        const symbol = String(b.symbol).toUpperCase();
        return { symbol, score: indicators.get(symbol)?.score ?? null };
      })
      .filter((x): x is { symbol: string; score: number } =>
        x.score != null && x.score >= AUTO_MIN_SCORE && x.score <= AUTO_MAX_SCORE,
      )
      .sort((a, b) => b.score - a.score || a.symbol.localeCompare(b.symbol));

    const maxStarts = intEnv("AUTO_MODE_MAX_STARTS_PER_TICK", 3, 1, 20);
    const delayMs = intEnv("AUTO_MODE_START_DELAY_MS", 10_000, 0, 120_000);
    // Открытые позиции приоритетнее рейтинговых стартов, общий лимит стартов
    // за тик один — рестарт не поднимает весь флот разом.
    const plan: { symbol: string; score: number | null; open: boolean }[] = [
      ...openRecovery.map((symbol) => ({
        symbol,
        score: indicators.get(symbol)?.score ?? null,
        open: true,
      })),
      ...toStart
        .filter((x) => !openSymbols.has(x.symbol))
        .map((x) => ({ ...x, open: false })),
    ].slice(0, maxStarts);

    for (let i = 0; i < plan.length; i++) {
      const { symbol, score, open } = plan[i];
      try {
        const res = await startBotProcess(symbol);
        if (res.ok) {
          actions.push(`start ${symbol} (${open ? "open-position" : `score=${score}`})`);
          logger.info(
            { symbol, score, openPosition: open },
            open
              ? "[auto-mode] started bot: open position recovery"
              : "[auto-mode] started bot: rating 95-100",
          );
        } else {
          logger.warn({ symbol, reason: res.error ?? res.message }, "[auto-mode] start failed");
        }
      } catch (e) {
        logger.warn({ symbol, err: String(e) }, "[auto-mode] start threw");
      }
      if (i < plan.length - 1 && delayMs > 0) {
        await new Promise((r) => setTimeout(r, delayMs));
      }
    }

    saveAutoMode({
      ...getAutoMode(),
      last_tick_at: new Date().toISOString(),
      last_action: actions.length > 0 ? actions.join("; ") : "no changes",
    });
  } catch (e) {
    logger.warn({ err: String(e) }, "[auto-mode] tick failed");
  } finally {
    ticking = false;
  }
}
