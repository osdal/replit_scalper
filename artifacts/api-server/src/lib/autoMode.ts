import fs from "fs";
import path from "path";
import { db, botsTable, tradesTable } from "@workspace/db";
import { sql } from "drizzle-orm";
import { BOT_DIR, BOT_ENV } from "../botPaths";
import { logger } from "./logger";
import { cancelPendingManualOrders } from "./manualOrders";
import { requestSoftStop, startBotProcess } from "../routes/bots";
import { isDailyLossTripped } from "../routes/live";
import {
  evaluateTrendStart,
  evaluateTrendStop,
  readTrendSnapshot,
  trendSnapshotUnavailableReason,
  type TrendAutoModeConfig,
  type TrendSnapshotRead,
  type TrendSymbolSnapshot,
} from "./trendDecision";

/**
 * Глобальный режим флота: «Ручной» (manual) / «Полуавтоматический» (semi_auto)
 * / «Авто» (auto).
 *
 * Семантика:
 *  • semi_auto — прежний «Ручной»: обычные входы бота по сигналам работают,
 *    автоматика флота (авто-старт/стоп по тренду) выключена;
 *  • manual — новый «Ручной»: автоматические входы бота и relay-входы
 *    запрещены, разрешены только явные одноразовые ручные ордера из диалога;
 *  • auto — авто-оркестратор по trend-снимку.
 *
 * Флаг хранится per-env в data/auto_mode_<env>.json. У live и testnet отдельные
 * API-контейнеры (свой BOT_ENV и своя БД), поэтому переключатели независимы.
 * Режим живёт на сервере, а не в браузере: оркестратор работает и с закрытым
 * дашбордом.
 *
 * Источник решений — снимок отдельного trend-сервиса data/trend_<env>.json
 * (services/trend), основной блок по закрытым 4h-свечам (preliminary=false).
 * Ранний early-блок по незакрытой 4h — только для отображения в дашборде.
 *
 * Правила авто-режима:
 *  • старт: recommendation TREND_LONG/TREND_SHORT + trend STRONG_UP/STRONG_DOWN,
 *    |trend_score| >= 50, trend_strength >= 40, reversal_probability < 60
 *    (пороги и списки — services/trend/config.json → auto_mode; дублируются в
 *    снимке, при отсутствии берутся дефолты);
 *  • работающий бот: мягкая остановка (stop_source="auto_trend"), если
 *    trend=FLAT / recommendation=NO_TRADE или WATCH_REVERSAL / |score| < 20 /
 *    reversal_probability >= 60;
 *  • ручная остановка (stop_source="manual") — приоритет: авто её не отменяет;
 *  • мягко остановленный автоматикой бот снова стартует, когда тренд вернулся;
 *  • при рестарте API флот не поднимается целиком: в ручном режиме стартует
 *    только оператор, в авто — этот тик, а боты с открытыми позициями
 *    восстанавливаются по одному в приоритете, чтобы позиции не остались без
 *    управления;
 *  • если снимка нет / он устарел (age > snapshot_max_age_sec) / status != "ok",
 *    новые старты и мягкие остановки НЕ выполняются, но open-position recovery
 *    сохраняется;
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

function intEnv(name: string, fallback: number, min: number, max: number): number {
  const raw = Number(process.env[name]);
  if (!Number.isFinite(raw)) return fallback;
  return Math.max(min, Math.min(max, Math.trunc(raw)));
}

function decisionMap(read: TrendSnapshotRead): Map<string, TrendSymbolSnapshot> {
  const map = new Map<string, TrendSymbolSnapshot>();
  const symbols = read.snapshot?.symbols;
  if (!symbols || typeof symbols !== "object") return map;
  for (const [key, value] of Object.entries(symbols)) {
    if (!value || typeof value !== "object") continue;
    const symbol = String(value.symbol || key).toUpperCase();
    if (symbol) map.set(symbol, value);
  }
  return map;
}

function trendLabel(d: TrendSymbolSnapshot | undefined): string {
  if (!d) return "trend=n/a";
  return `trend=${d.trend} score=${d.trend_score} strength=${d.trend_strength} rev=${d.reversal_probability}`;
}

let ticking = false;

/**
 * Один проход авто-оркестратора. Вызывается по таймеру (~60 с) из index.ts и
 * сразу после включения режима. Защищён от наложения: если предыдущий проход
 * ещё выполняется, новый пропускается.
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

    const trend = readTrendSnapshot({ env: BOT_ENV });
    const cfg: TrendAutoModeConfig = trend.auto_mode;
    const decisions = decisionMap(trend);
    const usable = trend.usable;
    if (!usable) {
      logger.info(
        { status: trend.status, stale: trend.stale, ageSec: trend.age_sec, error: trend.error },
        `[auto-mode] trend snapshot unusable (${trendSnapshotUnavailableReason(trend)}) — starts/stops skipped, open recovery kept`,
      );
    }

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

    const actions: string[] = [];

    // 1) Мягкая остановка работающих ботов по trend-снимку. При непригодном
    //    снимке шаг пропускается целиком; при отсутствии решения по символу
    //    (warming/ошибка) бота тоже не останавливаем. Ручную остановку не
    //    трогаем (stop_requested уже взведён оператором).
    if (usable) {
      for (const bot of running) {
        if (bot.stop_requested) continue;
        const symbol = String(bot.symbol).toUpperCase();
        const decision = decisions.get(symbol);
        if (!decision) continue;
        const stopEval = evaluateTrendStop(decision, cfg);
        if (!stopEval.ok) continue;
        const res = await requestSoftStop(symbol, "auto_trend");
        if (res.ok) {
          actions.push(`stop ${symbol} (${trendLabel(decision)}; ${stopEval.reason})`);
          logger.info(
            {
              symbol,
              trend: decision.trend,
              trendScore: decision.trend_score,
              trendStrength: decision.trend_strength,
              reversalProbability: decision.reversal_probability,
              recommendation: decision.recommendation,
              reason: stopEval.reason,
            },
            "[auto-mode] soft stop: trend rule",
          );
        } else {
          logger.warn({ symbol, reason: res.message }, "[auto-mode] soft stop failed");
        }
      }
    }

    // 2) Восстановление ботов с ОТКРЫТОЙ позицией. После рестарта API такие
    //    боты не должны остаться без управления, даже если тренд против или
    //    снимок недоступен: это не новый вход, а продолжение ведения уже
    //    открытой сделки. Неподходящий тренд обработает шаг 1 на следующем
    //    тике (мягкая остановка до флэта).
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

    // 3) Авто-запуск tradable-ботов по правилам тренда (только при пригодном
    //    снимке; early-блок не используется).
    const toStart = usable
      ? candidates
        .map((b) => {
          const symbol = String(b.symbol).toUpperCase();
          const decision = decisions.get(symbol);
          const evalRes = evaluateTrendStart(decision, cfg);
          return { symbol, decision, evalRes };
        })
        .filter((x) => x.evalRes.ok && x.decision != null)
        .sort((a, b) =>
          Math.abs(Number(b.decision!.trend_score)) - Math.abs(Number(a.decision!.trend_score))
          || Number(b.decision!.trend_strength) - Number(a.decision!.trend_strength)
          || a.symbol.localeCompare(b.symbol),
        )
      : [];
    if (usable && candidates.length > 0) {
      for (const cand of candidates) {
        const symbol = String(cand.symbol).toUpperCase();
        const dec = decisions.get(symbol);
        if (!dec) {
          logger.debug({ symbol }, "[auto-mode] start skipped: symbol not ready in trend snapshot");
        }
      }
    }

    const maxStarts = intEnv("AUTO_MODE_MAX_STARTS_PER_TICK", 3, 1, 20);
    const delayMs = intEnv("AUTO_MODE_START_DELAY_MS", 10_000, 0, 120_000);
    // Открытые позиции приоритетнее новых входов, общий лимит стартов за тик
    // один — рестарт не поднимает весь флот разом.
    const plan: {
      symbol: string;
      decision: TrendSymbolSnapshot | undefined;
      open: boolean;
    }[] = [
      ...openRecovery.map((symbol) => ({
        symbol,
        decision: decisions.get(symbol),
        open: true,
      })),
      ...toStart
        .filter((x) => !openSymbols.has(x.symbol))
        .map((x) => ({ symbol: x.symbol, decision: x.decision, open: false })),
    ].slice(0, maxStarts);

    for (let i = 0; i < plan.length; i++) {
      const { symbol, decision, open } = plan[i];
      try {
        const res = await startBotProcess(symbol);
        if (res.ok) {
          const trendPart = trendLabel(decision);
          const side = evaluateTrendStart(decision, cfg).side;
          actions.push(
            open
              ? `start ${symbol} (open-position; ${trendPart})`
              : `start ${symbol} (${decision?.recommendation ?? "n/a"} ${side ?? ""} ${trendPart})`.replace(/\s+/g, " "),
          );
          logger.info(
            {
              symbol,
              openPosition: open,
              trend: decision?.trend ?? null,
              trendScore: decision?.trend_score ?? null,
              trendStrength: decision?.trend_strength ?? null,
              reversalProbability: decision?.reversal_probability ?? null,
              recommendation: decision?.recommendation ?? null,
              side,
            },
            open
              ? "[auto-mode] started bot: open position recovery"
              : "[auto-mode] started bot: trend rule",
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

    let lastAction = actions.length > 0 ? actions.join("; ") : "no changes";
    if (!usable && actions.length === 0) {
      lastAction = `no changes (trend snapshot unusable: ${trendSnapshotUnavailableReason(trend)})`;
    }

    saveAutoMode({
      ...getAutoMode(),
      last_tick_at: new Date().toISOString(),
      last_action: lastAction,
    });
  } catch (e) {
    logger.warn({ err: String(e) }, "[auto-mode] tick failed");
  } finally {
    ticking = false;
  }
}
