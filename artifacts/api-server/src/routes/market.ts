import { Router } from "express";
import { computeAdx, getKlines } from "../adx-lib";
import { logger } from "../lib/logger";

const router = Router();

export const MARKET_TIMEFRAMES = ["5m", "15m", "1h", "4h", "1d"] as const;

const TIMEFRAME_LIMIT: Record<string, number> = {
  "5m": 160,
  "15m": 160,
  "1h": 160,
  "4h": 160,
  "1d": 120,
};

const CACHE_TTL_MS = 30_000;
const cache = new Map<string, { at: number; payload: unknown }>();

function num(v: unknown): number {
  const n = parseFloat(String(v));
  return Number.isFinite(n) ? n : 0;
}

interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  bb_upper: number | null;
  bb_middle: number | null;
  bb_lower: number | null;
  ema20: number | null;
  ema50: number | null;
}

function calcEmaSeries(values: number[], period: number): (number | null)[] {
  const out: (number | null)[] = new Array(values.length).fill(null);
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

export function buildCandles(klines: any[]): Candle[] {
  const closes = klines.map((k) => num(k[4]));
  const ema20 = calcEmaSeries(closes, 20);
  const ema50 = calcEmaSeries(closes, 50);
  const bbPeriod = 20;
  return klines.map((k, i) => {
    const close = closes[i];
    let bbMiddle: number | null = null;
    let bbUpper: number | null = null;
    let bbLower: number | null = null;
    if (i >= bbPeriod - 1) {
      const slice = closes.slice(i - bbPeriod + 1, i + 1);
      const mean = slice.reduce((a, b) => a + b, 0) / bbPeriod;
      const variance = slice.reduce((a, b) => a + (b - mean) ** 2, 0) / bbPeriod;
      const sd = Math.sqrt(variance);
      bbMiddle = mean;
      bbUpper = mean + 2 * sd;
      bbLower = mean - 2 * sd;
    }
    return {
      time: num(k[0]),
      open: num(k[1]),
      high: num(k[2]),
      low: num(k[3]),
      close,
      volume: num(k[5]),
      bb_upper: bbUpper,
      bb_middle: bbMiddle,
      bb_lower: bbLower,
      ema20: ema20[i],
      ema50: ema50[i],
    };
  });
}

/**
 * GET /api/market/candles?symbol=BTCUSDT&timeframe=5m
 *
 * Свечи Binance Futures + Bollinger(20,2) + EMA20/50 + объём и ADX (сила
 * тренда, 0..100) для диалога ручной сделки. Только чтение/расчёт, торговую
 * логику ботов не трогает. Короткий кэш 30 c, чтобы переключение таймфреймов
 * в диалоге не долбило REST.
 */
router.get("/candles", async (req, res) => {
  try {
    const symbol = String(req.query.symbol ?? "").trim().toUpperCase();
    const timeframe = String(req.query.timeframe ?? "5m").trim();
    if (!/^[A-Z0-9]{4,30}$/.test(symbol)) {
      return res.status(400).json({ error: "symbol required (e.g. BTCUSDT)" });
    }
    if (!(MARKET_TIMEFRAMES as readonly string[]).includes(timeframe)) {
      return res.status(400).json({
        error: `timeframe must be one of ${MARKET_TIMEFRAMES.join(", ")}`,
      });
    }
    const limitRaw = Number(req.query.limit);
    const limit = Number.isFinite(limitRaw) && limitRaw > 0
      ? Math.min(Math.max(Math.trunc(limitRaw), 50), 500)
      : TIMEFRAME_LIMIT[timeframe] ?? 160;

    const key = `${symbol}|${timeframe}|${limit}`;
    const cached = cache.get(key);
    if (cached && Date.now() - cached.at < CACHE_TTL_MS) {
      return res.json(cached.payload);
    }

    const klines = await getKlines(symbol, timeframe, limit);
    const candles = buildCandles(klines);
    const highs = candles.map((c) => c.high);
    const lows = candles.map((c) => c.low);
    const closes = candles.map((c) => c.close);
    const adxRaw = computeAdx(highs, lows, closes, 14);
    const adx = Number.isFinite(adxRaw) && adxRaw > 0
      ? Number(adxRaw.toFixed(2))
      : null;
    const last = candles[candles.length - 1] ?? null;
    const payload = {
      symbol,
      timeframe,
      candles,
      indicators: {
        adx,
        trend_strength: adx,
        bb_period: 20,
        bb_stddev: 2,
        last_close: last?.close ?? null,
        last_bb_upper: last?.bb_upper ?? null,
        last_bb_middle: last?.bb_middle ?? null,
        last_bb_lower: last?.bb_lower ?? null,
        last_ema20: last?.ema20 ?? null,
        last_ema50: last?.ema50 ?? null,
      },
      updated_at: new Date().toISOString(),
    };
    cache.set(key, { at: Date.now(), payload });
    // Ограничиваем рост кэша (символы × таймфреймы × limit).
    if (cache.size > 500) {
      const oldest = cache.keys().next().value;
      if (oldest) cache.delete(oldest);
    }
    return res.json(payload);
  } catch (e: any) {
    logger.warn({ err: e?.message || String(e) }, "[market] candles failed");
    return res.status(502).json({ error: e?.message || "failed to load candles" });
  }
});

export default router;
