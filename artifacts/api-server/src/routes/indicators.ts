import { Router } from "express";
import { db, botsTable } from "@workspace/db";
import { getSymbolIndicators } from "../lib/marketIndicators";

const router = Router();

/**
 * GET /api/indicators?symbols=APUSDT,1000BONKUSDT&timeframe=5m
 *
 * Рекомендательные ATR%/EMA20 по публичным klines Binance. Торговую логику
 * ботов не трогает. Если symbols не переданы — берём все символы из таблицы
 * bots (актуальный список того, что ведёт дашборд).
 */
async function defaultSymbols(): Promise<string[]> {
  const rows = await db.selectDistinct({ symbol: botsTable.symbol }).from(botsTable);
  return [...new Set(rows.map((r) => String(r.symbol ?? "").toUpperCase()).filter(Boolean))].sort();
}

router.get("/", async (req, res) => {
  try {
    const raw = String(req.query.symbols ?? "").trim();
    const timeframe = String(req.query.timeframe ?? "5m").trim() || "5m";
    const symbols = raw
      ? raw.split(",").map((s) => s.trim()).filter(Boolean)
      : await defaultSymbols();

    // Ограничение на размер пачки — защита от случайного «вселенная целиком».
    const unique = [...new Set(symbols.map((s) => s.toUpperCase()))].slice(0, 120);
    if (unique.length === 0) {
      res.json({ timeframe, indicators: [] });
      return;
    }

    const indicators = await getSymbolIndicators(unique, timeframe);
    res.json({ timeframe, indicators });
  } catch (e) {
    res.status(500).json({ error: String(e) });
  }
});

export default router;
