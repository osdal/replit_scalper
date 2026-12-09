import { getKlines } from "../adx-lib";
import { logger } from "./logger";

/**
 * Рекомендательные рыночные индикаторы для дашборда.
 *
 * ВАЖНО: этот модуль ничего не меняет в торговой логике ботов. Он только
 * считает ATR/EMA20 по публичным klines Binance и отдаёт их в UI.
 *
 * ATR(14) — Wilder. Показываем в процентах от цены закрытия, чтобы значения
 * были сопоставимы между символами с разной ценой (BTC и 1000PEPE).
 * EMA20 — стандартная экспоненциальная средняя по close.
 */

export type AtrRegime = "LOW" | "MID" | "HIGH";
export type EmaTrend = "up" | "down" | "flat";

export interface SymbolIndicator {
  symbol: string;
  timeframe: string;
  price: number | null;
  atr: number | null;
  /** ATR(14) в % от последней цены. */
  atr_pct: number | null;
  /** Средний ATR% за окно режима (последние ~200 баров). */
  atr_avg_pct: number | null;
  /** Положение текущего ATR% внутри собственной истории символа (0..1). */
  atr_percentile: number | null;
  atr_regime: AtrRegime | null;
  ema20: number | null;
  /** Отклонение цены от EMA20, % (price/ema20 - 1). */
  ema_dev_pct: number | null;
  /** Наклон EMA20 за последние 10 баров, %. */
  ema_slope_pct: number | null;
  ema_trend: EmaTrend | null;
  bars: number;
  updated_at: string;
  error?: string | null;
}

const ATR_PERIOD = 14;
const EMA_PERIOD = 20;
const EMA_SLOPE_BARS = 10;
const REGIME_WINDOW = 200;
// 400 пятиминутных баров ≈ 33 часа: достаточно для локального режима ATR,
// но не раздувает вес запросов klines.
const BARS = 400;
const CACHE_TTL_MS = 120_000;
// Ошибку (Binance rate-limit/сеть) кэшируем ненадолго: иначе каждый 60-секундный
// опрос UI заново дёргает REST, а при сбое на одном символе балл скачет к
// «нет данных» и обратно.
const ERROR_CACHE_TTL_MS = 30_000;
const MAX_CONCURRENT = 4;
const STAGGER_MS = 150;

const FLAT_SLOPE_PCT = 0.1;

const cache = new Map<string, { at: number; value: SymbolIndicator }>();
const inflight = new Map<string, Promise<SymbolIndicator>>();

function emptyIndicator(symbol: string, timeframe: string, error?: string): SymbolIndicator {
  return {
    symbol,
    timeframe,
    price: null,
    atr: null,
    atr_pct: null,
    atr_avg_pct: null,
    atr_percentile: null,
    atr_regime: null,
    ema20: null,
    ema_dev_pct: null,
    ema_slope_pct: null,
    ema_trend: null,
    bars: 0,
    updated_at: new Date().toISOString(),
    error: error ?? null,
  };
}

function emaSeries(values: number[], period: number): number[] {
  const out: number[] = new Array(values.length).fill(NaN);
  if (values.length < period) return out;
  const k = 2 / (period + 1);
  let ema = values.slice(0, period).reduce((a, b) => a + b, 0) / period;
  out[period - 1] = ema;
  for (let i = period; i < values.length; i++) {
    ema = values[i] * k + ema * (1 - k);
    out[i] = ema;
  }
  return out;
}

/** Wilder ATR, выровненный по индексу close: atrAtClose[i] соответствует closes[i]. */
function atrAtClose(highs: number[], lows: number[], closes: number[], period: number): number[] {
  const n = closes.length;
  const out: number[] = new Array(n).fill(NaN);
  if (n < period + 1) return out;

  const tr: number[] = [];
  for (let i = 1; i < n; i++) {
    tr.push(
      Math.max(
        highs[i] - lows[i],
        Math.abs(highs[i] - closes[i - 1]),
        Math.abs(lows[i] - closes[i - 1])
      )
    );
  }

  let atr = tr.slice(0, period).reduce((a, b) => a + b, 0) / period;
  // tr[period - 1] относится к close[period], поэтому ATR кладём туда же.
  out[period] = atr;
  for (let j = period; j < tr.length; j++) {
    atr = (atr * (period - 1) + tr[j]) / period;
    out[j + 1] = atr;
  }
  return out;
}

function computeIndicator(
  symbol: string,
  timeframe: string,
  klines: any[]
): SymbolIndicator {
  // Binance klines включают текущую, ещё НЕ закрытую свечу: её high/low/close
  // меняются каждым тиком. Если считать EMA20/ATR по ней, то рекомендательный
  // балл и порядок строк «прыгают» каждые 2 минуты (кэш), хотя таймфрейм 4h.
  // Поэтому метрики считаем только по закрытым барам (close_time < now), а
  // price оставляем живой — он нужен для отображения текущей цены.
  const now = Date.now();
  const closed = klines.filter((k) => {
    const closeTime = Number(k?.[6]);
    return Number.isFinite(closeTime) && closeTime < now;
  });
  const bars = closed.length >= ATR_PERIOD + EMA_PERIOD + 2 ? closed : klines;
  const n = bars.length;
  if (n < ATR_PERIOD + EMA_PERIOD + 2) {
    throw new Error(`not enough bars: ${n}`);
  }

  const highs = bars.map((k) => Number(k[2]));
  const lows = bars.map((k) => Number(k[3]));
  const closes = bars.map((k) => Number(k[4]));
  if (closes.some((v) => !Number.isFinite(v) || v <= 0)) {
    throw new Error("bad close values");
  }

  const lastClose = closes[n - 1];
  const liveClose = Number(klines[klines.length - 1]?.[4]);
  const price = Number.isFinite(liveClose) && liveClose > 0 ? liveClose : lastClose;
  const atrSeries = atrAtClose(highs, lows, closes, ATR_PERIOD);
  const atrPctSeries: number[] = [];
  for (let i = ATR_PERIOD; i < n; i++) {
    const a = atrSeries[i];
    if (Number.isFinite(a) && closes[i] > 0) {
      atrPctSeries.push((a / closes[i]) * 100);
    }
  }
  const atr = Number.isFinite(atrSeries[n - 1]) ? atrSeries[n - 1] : null;
  const atrPct = atrPctSeries.length ? atrPctSeries[atrPctSeries.length - 1] : null;

  const regimeWindow = atrPctSeries.slice(-REGIME_WINDOW);
  const atrAvgPct = regimeWindow.length
    ? regimeWindow.reduce((a, b) => a + b, 0) / regimeWindow.length
    : null;
  let atrPercentile: number | null = null;
  let atrRegime: AtrRegime | null = null;
  if (atrPct != null && regimeWindow.length >= 20) {
    const below = regimeWindow.filter((v) => v <= atrPct).length;
    atrPercentile = below / regimeWindow.length;
    atrRegime = atrPercentile <= 1 / 3 ? "LOW" : atrPercentile >= 2 / 3 ? "HIGH" : "MID";
  }

  const ema = emaSeries(closes, EMA_PERIOD);
  const ema20 = Number.isFinite(ema[n - 1]) ? ema[n - 1] : null;
  const emaPrev = n - 1 - EMA_SLOPE_BARS >= 0 ? ema[n - 1 - EMA_SLOPE_BARS] : NaN;
  const emaDevPct = ema20 != null ? (price / ema20 - 1) * 100 : null;
  const emaSlopePct =
    ema20 != null && Number.isFinite(emaPrev) && emaPrev > 0
      ? (ema20 / emaPrev - 1) * 100
      : null;
  const emaTrend: EmaTrend | null =
    emaSlopePct == null
      ? null
      : Math.abs(emaSlopePct) < FLAT_SLOPE_PCT
        ? "flat"
        : emaSlopePct > 0
          ? "up"
          : "down";

  return {
    symbol,
    timeframe,
    price,
    atr: atr != null ? Number(atr.toPrecision(8)) : null,
    atr_pct: atrPct != null ? Number(atrPct.toFixed(4)) : null,
    atr_avg_pct: atrAvgPct != null ? Number(atrAvgPct.toFixed(4)) : null,
    atr_percentile: atrPercentile != null ? Number(atrPercentile.toFixed(3)) : null,
    atr_regime: atrRegime,
    ema20: ema20 != null ? Number(ema20.toPrecision(10)) : null,
    ema_dev_pct: emaDevPct != null ? Number(emaDevPct.toFixed(4)) : null,
    ema_slope_pct: emaSlopePct != null ? Number(emaSlopePct.toFixed(4)) : null,
    ema_trend: emaTrend,
    bars: n,
    updated_at: new Date().toISOString(),
    error: null,
  };
}

export async function getSymbolIndicator(
  symbol: string,
  timeframe: string
): Promise<SymbolIndicator> {
  const sym = String(symbol ?? "").trim().toUpperCase();
  const tf = String(timeframe ?? "").trim() || "5m";
  if (!sym) return emptyIndicator(sym, tf, "empty symbol");

  const key = `${sym}|${tf}`;
  const cached = cache.get(key);
  if (cached) {
    const ttl = cached.value.error ? ERROR_CACHE_TTL_MS : CACHE_TTL_MS;
    if (Date.now() - cached.at < ttl) return cached.value;
  }

  const existing = inflight.get(key);
  if (existing) return existing;

  const promise = (async (): Promise<SymbolIndicator> => {
    try {
      const klines = await getKlines(sym, tf, BARS);
      const value = computeIndicator(sym, tf, klines);
      cache.set(key, { at: Date.now(), value });
      return value;
    } catch (e) {
      const message = (e as Error)?.message ?? String(e);
      logger.warn({ symbol: sym, timeframe: tf, err: message }, "[indicators] failed");
      const value = emptyIndicator(sym, tf, message);
      cache.set(key, { at: Date.now(), value });
      return value;
    } finally {
      inflight.delete(key);
    }
  })();

  inflight.set(key, promise);
  return promise;
}

/**
 * Пакетный расчёт с ограничением параллелизма и разносом стартов, чтобы не
 * устраивать burst по REST Binance (общий IP с ботами).
 */
export async function getSymbolIndicators(
  symbols: string[],
  timeframe: string
): Promise<SymbolIndicator[]> {
  const list = [...new Set(symbols.map((s) => String(s ?? "").trim().toUpperCase()).filter(Boolean))];
  const out: SymbolIndicator[] = new Array(list.length);
  let next = 0;
  let lastStart = 0;

  const reserveStartSlot = async () => {
    const now = Date.now();
    const target = Math.max(now, lastStart + STAGGER_MS);
    lastStart = target;
    if (target > now) await new Promise((r) => setTimeout(r, target - now));
  };

  const workers = Array.from({ length: Math.min(MAX_CONCURRENT, list.length) }, async () => {
    for (;;) {
      const idx = next++;
      if (idx >= list.length) return;
      await reserveStartSlot();
      out[idx] = await getSymbolIndicator(list[idx], timeframe);
    }
  });
  await Promise.all(workers);
  return out;
}
