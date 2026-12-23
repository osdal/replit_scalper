import { Router } from "express";
import { db, botsTable, manualOrdersTable } from "@workspace/db";
import { and, desc, eq, sql } from "drizzle-orm";
import { getAutoMode } from "../lib/autoMode";
import { ensureManualOrdersTable } from "../lib/manualOrders";
import { startBotProcess } from "./bots";
import { logger } from "../lib/logger";

const router = Router();

function parseNum(v: unknown): number {
  const n = Number(v);
  return Number.isFinite(n) ? n : NaN;
}

function normalizeSide(v: unknown): "LONG" | "SHORT" | null {
  const s = String(v ?? "").trim().toUpperCase();
  if (s === "LONG" || s === "BUY") return "LONG";
  if (s === "SHORT" || s === "SELL") return "SHORT";
  return null;
}

function serializeOrder(row: typeof manualOrdersTable.$inferSelect) {
  let result: unknown = null;
  if (row.result) {
    try { result = JSON.parse(row.result); } catch { result = row.result; }
  }
  return {
    id: row.id,
    symbol: row.symbol,
    side: row.side,
    volume_usd: row.volume_usd,
    sl_pct: row.sl_pct,
    tp_pct: row.tp_pct,
    status: row.status,
    note: row.note,
    result,
    created_at: row.created_at,
    claimed_at: row.claimed_at,
    processed_at: row.processed_at,
  };
}

/**
 * POST /api/manual-orders
 * { symbol, side: "LONG"|"SHORT", volume_usd, sl_pct?, tp_pct? }
 *
 * Явный одноразовый ручной ордер из диалога. Принимается ТОЛЬКО в глобальном
 * режиме manual: сервер проверяет режим сам, а не полагается на UI. Бот при
 * необходимости стартует; ордер ложится в очередь и будет исполнен один раз.
 */
router.post("/", async (req, res) => {
  try {
    await ensureManualOrdersTable();
    if (getAutoMode().mode !== "manual") {
      return res.status(403).json({
        ok: false,
        error: "Manual orders are allowed only in global manual mode",
      });
    }
    const b = req.body || {};
    const symbol = String(b.symbol ?? "").trim().toUpperCase();
    if (!/^[A-Z0-9]{4,30}$/.test(symbol)) {
      return res.status(400).json({ ok: false, error: "symbol required (e.g. BTCUSDT)" });
    }
    const side = normalizeSide(b.side);
    if (!side) {
      return res.status(400).json({ ok: false, error: 'side must be "LONG" or "SHORT"' });
    }
    const volumeUsd = parseNum(b.volume_usd ?? b.volumeUsd);
    if (!Number.isFinite(volumeUsd) || volumeUsd <= 0) {
      return res.status(400).json({ ok: false, error: "volume_usd must be > 0" });
    }
    const slPct = b.sl_pct === undefined || b.sl_pct === "" ? 0.5 : parseNum(b.sl_pct);
    const tpPct = b.tp_pct === undefined || b.tp_pct === "" ? 1.0 : parseNum(b.tp_pct);
    if (!Number.isFinite(slPct) || slPct <= 0 || slPct >= 100) {
      return res.status(400).json({ ok: false, error: "sl_pct must be in (0, 100)" });
    }
    if (!Number.isFinite(tpPct) || tpPct <= 0 || tpPct >= 100) {
      return res.status(400).json({ ok: false, error: "tp_pct must be in (0, 100)" });
    }

    const [bot] = await db
      .select({ symbol: botsTable.symbol })
      .from(botsTable)
      .where(eq(botsTable.symbol, symbol))
      .limit(1);
    if (!bot) {
      return res.status(404).json({ ok: false, error: `Bot ${symbol} not found` });
    }

    // Запускаем процесс, если он ещё не работает. «Уже запущен» — не ошибка:
    // работающий бот сам заберёт ордер из очереди.
    const startRes = await startBotProcess(symbol);
    if (!startRes.ok) {
      const msg = String(startRes.message ?? "");
      const alreadyRunning = /already running/i.test(msg);
      if (!alreadyRunning) {
        return res.status(500).json({
          ok: false,
          error: startRes.error || startRes.message || "failed to start bot",
        });
      }
    }

    const now = new Date().toISOString();
    const [row] = await db
      .insert(manualOrdersTable)
      .values({
        symbol,
        side,
        volume_usd: volumeUsd,
        sl_pct: slPct,
        tp_pct: tpPct,
        status: "pending",
        created_at: now,
      })
      .returning();
    // Повторная проверка режима ПОСЛЕ вставки: переключение из manual могло
    // произойти, пока стартовал бот. Иначе заявка осталась бы pending и
    // исполнилась бы при следующем включении manual.
    if (getAutoMode().mode !== "manual") {
      const cancelledAt = new Date().toISOString();
      await db
        .update(manualOrdersTable)
        .set({ status: "cancelled", note: "cancelled: global mode changed", processed_at: cancelledAt })
        .where(eq(manualOrdersTable.id, row.id));
      return res.status(403).json({
        ok: false,
        error: "Manual orders are allowed only in global manual mode",
      });
    }
    logger.info(
      { orderId: row.id, symbol, side, volumeUsd, slPct, tpPct },
      "[manual-orders] queued",
    );
    return res.status(201).json({ ok: true, order: serializeOrder(row) });
  } catch (e: any) {
    logger.error({ err: e?.message || String(e) }, "[manual-orders] create failed");
    return res.status(500).json({ ok: false, error: e?.message || "failed" });
  }
});

/** GET /api/manual-orders?symbol=...&limit=... — последние заявки для UI. */
router.get("/", async (req, res) => {
  try {
    await ensureManualOrdersTable();
    const symbol = String(req.query.symbol ?? "").trim().toUpperCase();
    const limitRaw = Number(req.query.limit);
    const limit = Number.isFinite(limitRaw) && limitRaw > 0
      ? Math.min(Math.trunc(limitRaw), 100)
      : 20;
    const base = db.select().from(manualOrdersTable);
    const rows = symbol
      ? await base.where(eq(manualOrdersTable.symbol, symbol))
          .orderBy(desc(manualOrdersTable.id)).limit(limit)
      : await base.orderBy(desc(manualOrdersTable.id)).limit(limit);
    return res.json({ ok: true, orders: rows.map(serializeOrder) });
  } catch (e: any) {
    return res.status(500).json({ ok: false, error: e?.message || "failed" });
  }
});

/** GET /api/manual-orders/:id — статус конкретной заявки (опрос из диалога). */
router.get("/:id", async (req, res) => {
  try {
    await ensureManualOrdersTable();
    const id = Number(req.params.id);
    if (!Number.isFinite(id) || id <= 0) {
      return res.status(400).json({ ok: false, error: "invalid id" });
    }
    const [row] = await db
      .select()
      .from(manualOrdersTable)
      .where(eq(manualOrdersTable.id, Math.trunc(id)))
      .limit(1);
    if (!row) return res.status(404).json({ ok: false, error: "not found" });
    return res.json({ ok: true, order: serializeOrder(row) });
  } catch (e: any) {
    return res.status(500).json({ ok: false, error: e?.message || "failed" });
  }
});

/**
 * POST /api/manual-orders/claim  { symbol, claim_token? }
 *
 * Атомарно забирает самую старую pending-заявку символа. Повторный вызов
 * вернёт null (или следующую), поэтому один ордер не исполнится дважды даже
 * при пересечении циклов/рестартов бота. Вне режима manual ничего не отдаём.
 */
router.post("/claim", async (req, res) => {
  try {
    await ensureManualOrdersTable();
    if (getAutoMode().mode !== "manual") {
      return res.json({ ok: true, order: null });
    }
    const symbol = String(req.body?.symbol ?? "").trim().toUpperCase();
    if (!symbol) {
      return res.status(400).json({ ok: false, error: "symbol required" });
    }
    const claimToken = String(
      req.body?.claim_token ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    ).slice(0, 120);
    const now = new Date().toISOString();
    const claimed = await db
      .update(manualOrdersTable)
      .set({ status: "claimed", claim_token: claimToken, claimed_at: now })
      .where(and(
        eq(manualOrdersTable.status, "pending"),
        eq(manualOrdersTable.symbol, symbol),
        sql`${manualOrdersTable.id} = (
          SELECT id FROM manual_orders
           WHERE status = 'pending' AND symbol = ${symbol}
           ORDER BY id ASC LIMIT 1
        )`,
      ))
      .returning();
    const row = claimed[0];
    if (!row) return res.json({ ok: true, order: null });
    return res.json({
      ok: true,
      order: { ...serializeOrder(row), claim_token: claimToken },
    });
  } catch (e: any) {
    logger.warn({ err: e?.message || String(e) }, "[manual-orders] claim failed");
    return res.status(500).json({ ok: false, error: e?.message || "failed" });
  }
});

/**
 * POST /api/manual-orders/:id/ack  { claim_token, status: "done"|"failed", result?, note? }
 * Фиксирует итог исполнения (или отказа). Ack с чужим/устаревшим токеном
 * игнорируется, чтобы старый цикл не перетёр результат нового.
 */
router.post("/:id/ack", async (req, res) => {
  try {
    await ensureManualOrdersTable();
    const id = Number(req.params.id);
    if (!Number.isFinite(id) || id <= 0) {
      return res.status(400).json({ ok: false, error: "invalid id" });
    }
    const claimToken = String(req.body?.claim_token ?? "").trim();
    if (!claimToken) {
      return res.status(400).json({ ok: false, error: "claim_token required" });
    }
    const status = String(req.body?.status ?? "").trim().toLowerCase();
    if (status !== "done" && status !== "failed" && status !== "cancelled") {
      return res.status(400).json({ ok: false, error: 'status must be "done"|"failed"|"cancelled"' });
    }
    const resultRaw = req.body?.result;
    const resultJson = resultRaw === undefined ? null : JSON.stringify(resultRaw);
    const note = req.body?.note !== undefined && req.body?.note !== null
      ? String(req.body.note).slice(0, 1000)
      : null;
    const now = new Date().toISOString();
    const updated = await db
      .update(manualOrdersTable)
      .set({ status, result: resultJson, note, processed_at: now })
      .where(and(
        eq(manualOrdersTable.id, Math.trunc(id)),
        eq(manualOrdersTable.claim_token, claimToken),
        eq(manualOrdersTable.status, "claimed"),
      ))
      .returning();
    return res.json({ ok: true, updated: updated.length > 0 });
  } catch (e: any) {
    logger.warn({ err: e?.message || String(e) }, "[manual-orders] ack failed");
    return res.status(500).json({ ok: false, error: e?.message || "failed" });
  }
});

export default router;
