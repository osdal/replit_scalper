import { Router } from "express";
import { db, botsTable, manualOrdersTable } from "@workspace/db";
import { and, desc, eq } from "drizzle-orm";
import { getAutoMode } from "../lib/autoMode";
import {
  ensureManualOrdersTable,
  effectiveManualTtlSec,
  manualOrderCancelAt,
  manualOrderTtlSec,
  manualLimitCancelAt,
  manualLimitTtlSec,
  MANUAL_TTL_MIN_SEC,
  MANUAL_TTL_MAX_SEC,
  validateManualInvalidationConditions,
} from "../lib/manualOrders";
import { startBotProcess } from "./bots";
import { logger } from "../lib/logger";
import { analyzeManualOrderImage, ManualAiError } from "../lib/manualAi";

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
  let invalidationConditions: unknown = [];
  if (row.invalidation_conditions) {
    try {
      const parsed = JSON.parse(row.invalidation_conditions);
      if (Array.isArray(parsed)) invalidationConditions = parsed;
    } catch {
      invalidationConditions = [];
    }
  }
  const override = row.ttl_sec != null && row.ttl_sec > 0 ? Number(row.ttl_sec) : null;
  const ttlSec = effectiveManualTtlSec(override, manualOrderTtlSec());
  const limitTtlSec = effectiveManualTtlSec(override, manualLimitTtlSec());
  return {
    id: row.id,
    symbol: row.symbol,
    side: row.side,
    volume_usd: row.volume_usd,
    sl_pct: row.sl_pct,
    tp_pct: row.tp_pct,
    order_type: (row.order_type || "market").toLowerCase(),
    limit_price: row.limit_price ?? null,
    status: row.status,
    cancel_requested: Boolean(row.cancel_requested),
    note: row.note,
    result,
    created_at: row.created_at,
    claimed_at: row.claimed_at,
    processed_at: row.processed_at,
    // Время автоматической отмены: по TTL заявки (от created_at) и, для
    // занятых лимитных входов, от claimed_at (ожидание fill на бирже).
    // Если у заявки есть индивидуальный TTL (например, из рекомендации Claude
    // «1-2 часа»), берётся он, иначе глобальный env.
    ttl_sec: ttlSec,
    cancel_at: manualOrderCancelAt(row.created_at, override),
    limit_ttl_sec: limitTtlSec,
    limit_cancel_at: manualLimitCancelAt(row.claimed_at, override),
    // Условия отмены от Claude: текст для отображения и структурированный
    // список, который бот проверяет, пока лимит ждёт исполнения на бирже.
    invalidation: row.invalidation ?? null,
    invalidation_conditions: invalidationConditions,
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
    const orderTypeRaw = String(b.order_type ?? b.type ?? "market").trim().toLowerCase();
    if (orderTypeRaw !== "market" && orderTypeRaw !== "limit") {
      return res.status(400).json({ ok: false, error: 'order_type must be "market" or "limit"' });
    }
    const orderType = orderTypeRaw;
    let limitPrice: number | null = null;
    let ttlSec: number | null = null;
    const invalidationRaw = b.invalidation;
    let invalidation: string | null = null;
    if (Array.isArray(invalidationRaw)) {
      const joined = invalidationRaw.map((v: unknown) => String(v)).join("; ").trim();
      invalidation = joined ? joined.slice(0, 1000) : null;
    } else if (invalidationRaw !== undefined && invalidationRaw !== null) {
      const s = String(invalidationRaw).trim();
      invalidation = s ? s.slice(0, 1000) : null;
    }
    const invCondParsed = validateManualInvalidationConditions(
      b.invalidation_conditions ?? b.invalidationConditions,
    );
    if (invCondParsed.error) {
      return res.status(400).json({ ok: false, error: invCondParsed.error });
    }
    const invalidationConditions = invCondParsed.conditions.length
      ? JSON.stringify(invCondParsed.conditions)
      : null;
    if (orderType === "limit") {
      limitPrice = parseNum(b.limit_price ?? b.price);
      if (!Number.isFinite(limitPrice) || limitPrice <= 0) {
        return res.status(400).json({ ok: false, error: "limit_price must be > 0 for limit order" });
      }
      // Индивидуальный TTL отмены лимита (секунды) — например, вычисленный
      // из рекомендации Claude «1-2 часа» (середина = 90 мин). Если не задан,
      // действует глобальный MANUAL_ORDER_TTL_SEC / MANUAL_LIMIT_TTL_SEC.
      const ttlRaw = b.ttl_sec ?? b.cancel_after_sec;
      if (ttlRaw !== undefined && ttlRaw !== null && ttlRaw !== "") {
        const ttlNum = parseNum(ttlRaw);
        if (!Number.isFinite(ttlNum) || ttlNum < MANUAL_TTL_MIN_SEC || ttlNum > MANUAL_TTL_MAX_SEC) {
          return res.status(400).json({
            ok: false,
            error: `ttl_sec must be between ${MANUAL_TTL_MIN_SEC} and ${MANUAL_TTL_MAX_SEC}`,
          });
        }
        ttlSec = Math.round(ttlNum);
      }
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
        order_type: orderType,
        limit_price: limitPrice,
        ttl_sec: ttlSec,
        invalidation,
        invalidation_conditions: invalidationConditions,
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
      {
        orderId: row.id, symbol, side, volumeUsd, slPct, tpPct, orderType, limitPrice, ttlSec,
        invalidationConditions: invCondParsed.conditions,
      },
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
 * POST /api/manual-orders/ai-analyze
 * { prompt, image_data_url, provider?, api_key?, model? }
 *
 * Опциональный автоматический AI-разбор графика через бесплатный
 * vision-провайдер (Gemini / OpenRouter / Groq). Это параллельный путь к
 * ручному сценарию Claude web: эндпоинт только возвращает текст ответа
 * модели, не создаёт заявку и не меняет ручной поток.
 */
router.post("/ai-analyze", async (req, res) => {
  try {
    const b = req.body || {};
    const prompt = String(b.prompt ?? "").trim();
    const imageDataUrl = String(b.image_data_url ?? b.imageDataUrl ?? "").trim();
    const provider = String(b.provider ?? "").trim();
    const apiKey = String(b.api_key ?? b.apiKey ?? "").trim();
    const model = String(b.model ?? "").trim();
    if (!prompt) {
      return res.status(400).json({ ok: false, error: "prompt обязателен." });
    }
    if (!imageDataUrl) {
      return res.status(400).json({ ok: false, error: "image_data_url обязателен." });
    }
    const result = await analyzeManualOrderImage({
      prompt,
      imageDataUrl,
      provider: provider || undefined,
      apiKey: apiKey || undefined,
      model: model || undefined,
    });
    return res.json({ ok: true, ...result });
  } catch (e: any) {
    const status = e instanceof ManualAiError ? e.status : 500;
    if (!(e instanceof ManualAiError)) {
      logger.warn({ err: e?.message || String(e) }, "[manual-ai] analyze failed");
    }
    return res.status(status).json({
      ok: false,
      error: e?.message || "AI-анализ не удался",
    });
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
    const supportsLimit = req.body?.supports_limit === true;
    const [candidate] = await db
      .select()
      .from(manualOrdersTable)
      .where(and(
        eq(manualOrdersTable.status, "pending"),
        eq(manualOrdersTable.symbol, symbol),
      ))
      .orderBy(manualOrdersTable.id)
      .limit(1);
    if (!candidate) return res.json({ ok: true, order: null });
    // Старый бот (без поддержки лимитов) не должен забрать limit-заявку и
    // исполнить её как рыночную. Она ждёт в pending обновлённый процесс.
    if ((candidate.order_type || "market").toLowerCase() === "limit" && !supportsLimit) {
      return res.json({ ok: true, order: null });
    }
    const now = new Date().toISOString();
    const claimed = await db
      .update(manualOrdersTable)
      .set({ status: "claimed", claim_token: claimToken, claimed_at: now })
      .where(and(
        eq(manualOrdersTable.id, candidate.id),
        eq(manualOrdersTable.status, "pending"),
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
 * POST /api/manual-orders/:id/cancel
 * Пользовательская отмена заявки из диалога.
 *  • pending  — сразу cancelled (бот её ещё не забрал);
 *  • claimed  — выставляем cancel_requested=1, бот-poll снимет биржевой лимит
 *               и сам зафиксирует cancelled через ack;
 *  • финальные статусы — 409.
 */
router.post("/:id/cancel", async (req, res) => {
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
    if (row.status === "pending") {
      const now = new Date().toISOString();
      const [updated] = await db
        .update(manualOrdersTable)
        .set({
          status: "cancelled",
          note: row.note ?? "cancelled by user",
          processed_at: now,
        })
        .where(and(eq(manualOrdersTable.id, row.id), eq(manualOrdersTable.status, "pending")))
        .returning();
      if (!updated) {
        return res.status(409).json({ ok: false, error: "order state changed, retry" });
      }
      return res.json({ ok: true, order: serializeOrder(updated) });
    }
    if (row.status === "claimed") {
      const [updated] = await db
        .update(manualOrdersTable)
        .set({
          cancel_requested: 1,
          note: row.note ?? "cancel requested by user",
        })
        .where(eq(manualOrdersTable.id, row.id))
        .returning();
      return res.json({ ok: true, order: serializeOrder(updated), cancelling: true });
    }
    return res.status(409).json({ ok: false, error: `order already ${row.status}` });
  } catch (e: any) {
    logger.warn({ err: e?.message || String(e) }, "[manual-orders] cancel failed");
    return res.status(500).json({ ok: false, error: e?.message || "failed" });
  }
});

/**
 * POST /api/manual-orders/:id/progress  { claim_token, result?, note? }
 * Промежуточное состояние от бота (например, лимитный ордер уже на бирже).
 * Возвращает cancel_requested, чтобы бот мог отреагировать на отмену сразу.
 */
router.post("/:id/progress", async (req, res) => {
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
    const updates: Record<string, unknown> = {};
    if (req.body?.result !== undefined) {
      updates.result = JSON.stringify(req.body.result);
    }
    if (req.body?.note !== undefined && req.body?.note !== null) {
      updates.note = String(req.body.note).slice(0, 1000);
    }
    if (Object.keys(updates).length === 0) {
      return res.status(400).json({ ok: false, error: "result or note required" });
    }
    const updated = await db
      .update(manualOrdersTable)
      .set(updates)
      .where(and(
        eq(manualOrdersTable.id, Math.trunc(id)),
        eq(manualOrdersTable.claim_token, claimToken),
        eq(manualOrdersTable.status, "claimed"),
      ))
      .returning();
    if (!updated.length) {
      return res.status(409).json({ ok: false, error: "order not claimed by this token" });
    }
    return res.json({
      ok: true,
      updated: true,
      cancel_requested: Boolean(updated[0].cancel_requested),
      order: serializeOrder(updated[0]),
    });
  } catch (e: any) {
    logger.warn({ err: e?.message || String(e) }, "[manual-orders] progress failed");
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
