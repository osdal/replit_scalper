import fs from "fs";
import path from "path";
import { db, botsTable } from "@workspace/db";
import { BOT_DIR, BOT_ENV } from "../botPaths";
import { getSymbolIndicators } from "./marketIndicators";
import { logger } from "./logger";
import { requestSoftStop, startBotProcess } from "../routes/bots";
import { isDailyLossTripped } from "../routes/live";

/**
 * Глобальный режим флота: «Ручной» / «Авто».
 *
 * Флаг хранится per-env в data/auto_mode_<env>.json. У live и testnet отдельные
 * API-контейнеры (свой BOT_ENV и своя БД), поэтому переключатели независимы.
 * Режим живёт на сервере, а не в браузере: оркестратор работает и с закрытым
 * дашбордом.
 *
 * Правила авто-режима:
 *  • рейтинг 95–100 (гибридный балл 4h: 60% наклон EMA20 + 40% качество/ATR)
 *    и бот tradable (armed=1, не relay_only) → запускаем;
 *  • работающий бот с рейтингом <95 или без рейтинга → мягкая остановка
 *    (stop_source="auto_rating"), позиция доводится до флэта;
 *  • ручная остановка (stop_source="manual") — приоритет: авто её не отменяет;
 *  • мягко остановленный по рейтингу бот снова стартует, когда рейтинг вернулся.
 */

export type AutoMode = "manual" | "auto";

export interface AutoModeState {
  mode: AutoMode;
  updated_at: string;
  last_tick_at?: string;
  last_action?: string;
}

const MODE_FILE = path.resolve(BOT_DIR, "..", "data", `auto_mode_${BOT_ENV}.json`);

export function autoModeFile(): string {
  return MODE_FILE;
}

export function getAutoMode(): AutoModeState {
  try {
    const raw = JSON.parse(fs.readFileSync(MODE_FILE, "utf8")) as Partial<AutoModeState>;
    return {
      mode: raw?.mode === "auto" ? "auto" : "manual",
      updated_at: String(raw?.updated_at ?? ""),
      last_tick_at: raw?.last_tick_at ? String(raw.last_tick_at) : undefined,
      last_action: raw?.last_action ? String(raw.last_action) : undefined,
    };
  } catch {
    // Файла нет / битый JSON → безопасный ручной режим (никакой автоматики).
    return { mode: "manual", updated_at: "" };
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
    mode: mode === "auto" ? "auto" : "manual",
    updated_at: new Date().toISOString(),
  };
  saveAutoMode(next);
  logger.info({ mode: next.mode, env: BOT_ENV }, "[auto-mode] mode changed");
  return next;
}

/**
 * Зеркало recommendationScore из дашборда (RecommendationsTab.tsx): те же
 * входные данные /api/indicators (4h, только закрытые свечи), 0–100.
 */
export function recommendationScore(ind: {
  ema_slope_pct?: number | null;
  atr_pct?: number | null;
}): number {
  const slope = Math.abs(ind.ema_slope_pct ?? 0);
  const strength = Math.min(slope / 2, 1); // 2% наклона = максимум
  const atr = ind.atr_pct;
  const quality = atr != null && atr > 0 ? Math.min(slope / (1.5 * atr), 1) : strength;
  return Math.round(100 * (0.6 * strength + 0.4 * quality));
}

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
      if (ind.error || ind.ema_slope_pct == null) {
        indicators.set(symbol, { score: null, error: ind.error ?? "no ema_slope" });
      } else {
        indicators.set(symbol, { score: recommendationScore(ind) });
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

    // 2) Авто-запуск tradable-ботов с рейтингом 95–100.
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
    const batch = toStart.slice(0, maxStarts);
    for (let i = 0; i < batch.length; i++) {
      const { symbol, score } = batch[i];
      try {
        const res = await startBotProcess(symbol);
        if (res.ok) {
          actions.push(`start ${symbol} (score=${score})`);
          logger.info({ symbol, score }, "[auto-mode] started bot: rating 95-100");
        } else {
          logger.warn({ symbol, reason: res.error ?? res.message }, "[auto-mode] start failed");
        }
      } catch (e) {
        logger.warn({ symbol, err: String(e) }, "[auto-mode] start threw");
      }
      if (i < batch.length - 1 && delayMs > 0) {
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
