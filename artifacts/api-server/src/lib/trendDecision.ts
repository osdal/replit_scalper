import fs from "node:fs";
import path from "node:path";
import { BOT_DIR, BOT_ENV } from "../botPaths";

/**
 * Чтение снимка trend-сервиса (services/trend) и правила авто-режима.
 *
 * Trend-сервис — отдельный read-only процесс: считает внутридневной тренд и
 * вероятность разворота по публичным данным Binance Futures и атомарно пишет
 * data/trend_<env>.json (JSON по каждому символу из таблицы bots).
 *
 * Здесь только чтение снимка и чистые правила:
 *  • основной блок (preliminary=false) — только закрытые 4h;
 *  • early (preliminary=true) — вспомогательный, для старта/стопа НЕ используется;
 *  • при отсутствии/устаревании/не-ok снимке авто-режим не стартует и не
 *    останавливает ботов (open-position recovery при этом сохраняется).
 */

export type TrendLabel = string;
export type TrendRecommendation = string;
export type TrendReversalDirection = "UP" | "DOWN" | "NONE" | string;

export interface TrendDecision {
  symbol: string;
  time: string;
  trend: TrendLabel;
  trend_score: number;
  trend_strength: number;
  reversal_probability: number;
  reversal_direction: TrendReversalDirection;
  preliminary: boolean;
  signals: string[];
  recommendation: TrendRecommendation;
  meta?: Record<string, unknown>;
}

export interface TrendSymbolSnapshot extends TrendDecision {
  /** Ранний блок по незакрытой 4h-свече (preliminary=true); может отсутствовать. */
  early?: TrendDecision | null;
}

export interface TrendAutoModeConfig {
  start_score: number;
  start_min_strength: number;
  start_max_reversal: number;
  stop_score: number;
  stop_max_reversal: number;
  allowed_trends: string[];
  allowed_recommendations: string[];
}

export interface TrendSnapshot {
  schema_version?: number;
  env?: string;
  status?: string;
  updated_at?: string;
  updated_at_ms?: number;
  started_at?: string;
  preliminary_mode?: string;
  timeframes?: {
    main?: string;
    early?: string[];
    recompute?: string;
  };
  universe?: string[];
  universe_source?: string;
  universe_error?: string | null;
  warming_symbols?: string[];
  errors?: Record<string, Record<string, string>>;
  global_errors?: Record<string, string>;
  auto_mode?: Partial<TrendAutoModeConfig>;
  config?: {
    auto_mode?: Partial<TrendAutoModeConfig>;
    snapshot_max_age_sec?: number;
    min_bars?: Record<string, number>;
    thresholds?: Record<string, unknown>;
  };
  symbols?: Record<string, TrendSymbolSnapshot>;
  stats?: Record<string, unknown>;
}

export const DEFAULT_TREND_AUTO_MODE: TrendAutoModeConfig = {
  start_score: 50,
  start_min_strength: 40,
  start_max_reversal: 60,
  stop_score: 20,
  stop_max_reversal: 60,
  allowed_trends: ["STRONG_UP", "STRONG_DOWN"],
  allowed_recommendations: ["TREND_LONG", "TREND_SHORT"],
};

export const DEFAULT_TREND_SNAPSHOT_MAX_AGE_SEC = 1800;

export interface TrendSnapshotRead {
  file: string;
  available: boolean;
  /** true только если снимок есть, status="ok" и он не устарел. */
  usable: boolean;
  stale: boolean;
  age_sec: number | null;
  max_age_sec: number;
  status: string | null;
  error: string | null;
  updated_at: string | null;
  snapshot: TrendSnapshot | null;
  auto_mode: TrendAutoModeConfig;
}

export interface ReadTrendSnapshotOptions {
  file?: string;
  env?: string;
  nowMs?: number;
  maxAgeSec?: number;
}

function finiteNumber(value: unknown, fallback: number): number {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function upperList(value: unknown, fallback: string[]): string[] {
  if (!Array.isArray(value)) return [...fallback];
  const out = value
    .map((item) => String(item ?? "").trim().toUpperCase())
    .filter(Boolean);
  return out.length > 0 ? [...new Set(out)] : [...fallback];
}

/** Собирает эффективные пороги авто-режима: снимок → дефолты. */
export function resolveAutoModeConfig(snapshot?: TrendSnapshot | null): TrendAutoModeConfig {
  const fromConfig = snapshot?.config?.auto_mode ?? {};
  const fromRoot = snapshot?.auto_mode ?? {};
  const merged: Partial<TrendAutoModeConfig> = { ...fromConfig, ...fromRoot };
  return {
    start_score: finiteNumber(merged.start_score, DEFAULT_TREND_AUTO_MODE.start_score),
    start_min_strength: finiteNumber(
      merged.start_min_strength,
      DEFAULT_TREND_AUTO_MODE.start_min_strength,
    ),
    start_max_reversal: finiteNumber(
      merged.start_max_reversal,
      DEFAULT_TREND_AUTO_MODE.start_max_reversal,
    ),
    stop_score: finiteNumber(merged.stop_score, DEFAULT_TREND_AUTO_MODE.stop_score),
    stop_max_reversal: finiteNumber(
      merged.stop_max_reversal,
      DEFAULT_TREND_AUTO_MODE.stop_max_reversal,
    ),
    allowed_trends: upperList(merged.allowed_trends, DEFAULT_TREND_AUTO_MODE.allowed_trends),
    allowed_recommendations: upperList(
      merged.allowed_recommendations,
      DEFAULT_TREND_AUTO_MODE.allowed_recommendations,
    ),
  };
}

/** Путь к снимку текущего окружения (переопределяется TREND_SNAPSHOT_PATH / TREND_DATA_DIR). */
export function trendSnapshotFile(env: string = BOT_ENV): string {
  const fileOverride = (process.env.TREND_SNAPSHOT_PATH || "").trim();
  if (fileOverride) {
    return path.isAbsolute(fileOverride)
      ? fileOverride
      : path.resolve(BOT_DIR, "..", fileOverride);
  }
  const dataDirOverride = (process.env.TREND_DATA_DIR || "").trim();
  const dataDir = dataDirOverride
    ? (path.isAbsolute(dataDirOverride) ? dataDirOverride : path.resolve(BOT_DIR, "..", dataDirOverride))
    : path.resolve(BOT_DIR, "..", "data");
  return path.join(dataDir, `trend_${env}.json`);
}

function snapshotTimestampMs(snapshot: TrendSnapshot, mtimeMs: number | null): number | null {
  if (
    typeof snapshot.updated_at_ms === "number" &&
    Number.isFinite(snapshot.updated_at_ms) &&
    snapshot.updated_at_ms > 0
  ) {
    return snapshot.updated_at_ms;
  }
  if (typeof snapshot.updated_at === "string" && snapshot.updated_at.trim()) {
    const parsed = Date.parse(snapshot.updated_at);
    if (Number.isFinite(parsed)) return parsed;
  }
  if (mtimeMs != null && Number.isFinite(mtimeMs)) return mtimeMs;
  return null;
}

/**
 * Читает снимок и оценивает свежесть/пригодность. Никогда не бросает:
 * отсутствие или битый файл — это available=false + error.
 */
export function readTrendSnapshot(options: ReadTrendSnapshotOptions = {}): TrendSnapshotRead {
  const env = (options.env || BOT_ENV || "testnet").trim().toLowerCase();
  const file = options.file || trendSnapshotFile(env);
  const now = Number.isFinite(options.nowMs) ? Number(options.nowMs) : Date.now();

  let snapshot: TrendSnapshot | null = null;
  let error: string | null = null;
  let mtimeMs: number | null = null;

  try {
    const stat = fs.statSync(file);
    mtimeMs = stat.mtimeMs;
    const raw = fs.readFileSync(file, "utf8");
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      error = "trend snapshot is not a JSON object";
    } else {
      snapshot = parsed as TrendSnapshot;
    }
  } catch (e) {
    const err = e as NodeJS.ErrnoException | null;
    error = err?.code === "ENOENT"
      ? `trend snapshot not found: ${file}`
      : `failed to read trend snapshot: ${err?.message ?? String(e)}`;
  }

  const autoMode = resolveAutoModeConfig(snapshot);

  if (!snapshot) {
    return {
      file,
      available: false,
      usable: false,
      stale: false,
      age_sec: null,
      max_age_sec: finiteNumber(
        options.maxAgeSec,
        DEFAULT_TREND_SNAPSHOT_MAX_AGE_SEC,
      ),
      status: null,
      error,
      updated_at: null,
      snapshot: null,
      auto_mode: autoMode,
    };
  }

  const snapshotMaxAge = finiteNumber(
    snapshot.config?.snapshot_max_age_sec,
    DEFAULT_TREND_SNAPSHOT_MAX_AGE_SEC,
  );
  const maxAgeSec = Number.isFinite(options.maxAgeSec) && Number(options.maxAgeSec) > 0
    ? Number(options.maxAgeSec)
    : snapshotMaxAge > 0
      ? snapshotMaxAge
      : DEFAULT_TREND_SNAPSHOT_MAX_AGE_SEC;

  const status = typeof snapshot.status === "string" ? snapshot.status : null;
  const snapshotEnv = typeof snapshot.env === "string"
    ? snapshot.env.trim().toLowerCase()
    : "";
  if (snapshotEnv && env && snapshotEnv !== env && !error) {
    error = `snapshot env mismatch: file=${snapshotEnv}, expected=${env}`;
  }

  const tsMs = snapshotTimestampMs(snapshot, mtimeMs);
  const ageSec = tsMs == null ? null : Math.max(0, Math.round(((now - tsMs) / 1000) * 10) / 10);
  const stale = ageSec == null ? true : ageSec > maxAgeSec;
  const usable = !error && status === "ok" && !stale;

  return {
    file,
    available: true,
    usable,
    stale,
    age_sec: ageSec,
    max_age_sec: maxAgeSec,
    status,
    error,
    updated_at: typeof snapshot.updated_at === "string"
      ? snapshot.updated_at
      : (tsMs != null ? new Date(tsMs).toISOString() : null),
    snapshot,
    auto_mode: autoMode,
  };
}

/** Человекочитаемая причина, почему снимок непригоден для авто-решений. */
export function trendSnapshotUnavailableReason(read: TrendSnapshotRead): string {
  if (read.error) return read.error;
  if (!read.available) return "trend snapshot not available";
  if (read.status !== "ok") return `status=${read.status ?? "unknown"}`;
  if (read.stale) {
    return `stale: age ${read.age_sec ?? "?"}s > ${read.max_age_sec}s`;
  }
  return "trend snapshot not usable";
}

export interface TrendStartEvaluation {
  ok: boolean;
  side: "LONG" | "SHORT" | null;
  reason: string;
}

/**
 * Правило автозапуска (по основному блоку закрытой 4h-свечи):
 *  • recommendation = TREND_LONG/TREND_SHORT и trend = STRONG_UP/STRONG_DOWN
 *    (списки настраиваются в config.json → auto_mode);
 *  • направление trend и recommendation согласованы;
 *  • |trend_score| >= start_score (для long score >= +start_score,
 *    для short score <= -start_score);
 *  • trend_strength >= start_min_strength;
 *  • reversal_probability < start_max_reversal;
 *  • preliminary=false (early-блок не используется).
 */
export function evaluateTrendStart(
  decision: TrendDecision | null | undefined,
  cfg: TrendAutoModeConfig = DEFAULT_TREND_AUTO_MODE,
): TrendStartEvaluation {
  if (!decision) return { ok: false, side: null, reason: "no decision" };
  if (decision.preliminary !== false) {
    return { ok: false, side: null, reason: "preliminary=true" };
  }
  const trend = String(decision.trend ?? "").trim().toUpperCase();
  const rec = String(decision.recommendation ?? "").trim().toUpperCase();
  if (!cfg.allowed_recommendations.includes(rec)) {
    return { ok: false, side: null, reason: `recommendation=${rec || "n/a"}` };
  }
  if (!cfg.allowed_trends.includes(trend)) {
    return { ok: false, side: null, reason: `trend=${trend || "n/a"}` };
  }
  const trendSide: "LONG" | "SHORT" | null = trend.endsWith("_UP")
    ? "LONG"
    : trend.endsWith("_DOWN")
      ? "SHORT"
      : null;
  const recSide: "LONG" | "SHORT" | null = rec === "TREND_LONG"
    ? "LONG"
    : rec === "TREND_SHORT"
      ? "SHORT"
      : null;
  if (!trendSide || !recSide || trendSide !== recSide) {
    return {
      ok: false,
      side: null,
      reason: `direction mismatch trend=${trend || "n/a"} recommendation=${rec || "n/a"}`,
    };
  }
  const score = Number(decision.trend_score);
  const strength = Number(decision.trend_strength);
  const reversal = Number(decision.reversal_probability);
  if (!Number.isFinite(score)) return { ok: false, side: null, reason: "trend_score invalid" };
  if (!Number.isFinite(strength)) return { ok: false, side: null, reason: "trend_strength invalid" };
  if (!Number.isFinite(reversal)) {
    return { ok: false, side: null, reason: "reversal_probability invalid" };
  }
  if (trendSide === "LONG" ? score < cfg.start_score : score > -cfg.start_score) {
    return {
      ok: false,
      side: trendSide,
      reason: `score=${score} threshold=${trendSide === "LONG" ? cfg.start_score : -cfg.start_score}`,
    };
  }
  if (strength < cfg.start_min_strength) {
    return {
      ok: false,
      side: trendSide,
      reason: `strength=${strength} < ${cfg.start_min_strength}`,
    };
  }
  if (!(reversal < cfg.start_max_reversal)) {
    return {
      ok: false,
      side: trendSide,
      reason: `reversal=${reversal} >= ${cfg.start_max_reversal}`,
    };
  }
  return { ok: true, side: trendSide, reason: "ok" };
}

export function shouldStartTrendDecision(
  decision: TrendDecision | null | undefined,
  cfg: TrendAutoModeConfig = DEFAULT_TREND_AUTO_MODE,
): boolean {
  return evaluateTrendStart(decision, cfg).ok;
}

export interface TrendStopEvaluation {
  ok: boolean;
  reason: string;
}

/**
 * Правило мягкой остановки работающего бота:
 *  • trend = FLAT или recommendation = NO_TRADE / WATCH_REVERSAL;
 *  • |trend_score| < stop_score (по умолчанию 20);
 *  • reversal_probability >= stop_max_reversal (по умолчанию 60).
 * При отсутствии решения по символу правило не срабатывает: нет данных —
 * не останавливаем (свежесть/статус снимка проверяет вызывающий код).
 */
export function evaluateTrendStop(
  decision: TrendDecision | null | undefined,
  cfg: TrendAutoModeConfig = DEFAULT_TREND_AUTO_MODE,
): TrendStopEvaluation {
  if (!decision) return { ok: false, reason: "no decision" };
  if (decision.preliminary !== false) return { ok: false, reason: "preliminary=true" };
  const trend = String(decision.trend ?? "").trim().toUpperCase();
  const rec = String(decision.recommendation ?? "").trim().toUpperCase();
  const score = Number(decision.trend_score);
  const reversal = Number(decision.reversal_probability);
  const reasons: string[] = [];
  if (trend === "FLAT") reasons.push("trend=FLAT");
  if (rec === "NO_TRADE" || rec === "WATCH_REVERSAL") {
    reasons.push(`recommendation=${rec}`);
  }
  if (Number.isFinite(score) && Math.abs(score) < cfg.stop_score) {
    reasons.push(`|score|=${Math.abs(score)}<${cfg.stop_score}`);
  }
  if (Number.isFinite(reversal) && reversal >= cfg.stop_max_reversal) {
    reasons.push(`reversal=${reversal}>=${cfg.stop_max_reversal}`);
  }
  return reasons.length > 0
    ? { ok: true, reason: reasons.join(", ") }
    : { ok: false, reason: "hold" };
}

export function shouldStopTrendDecision(
  decision: TrendDecision | null | undefined,
  cfg: TrendAutoModeConfig = DEFAULT_TREND_AUTO_MODE,
): boolean {
  return evaluateTrendStop(decision, cfg).ok;
}
