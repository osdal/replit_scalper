import { db, MANUAL_ORDERS_CREATE_SQL, MANUAL_ORDERS_MIGRATIONS, manualOrdersTable } from "@workspace/db";
import { sql, eq } from "drizzle-orm";
import { logger } from "./logger";

/**
 * Ленивое создание таблицы manual_orders. DDL — из @workspace/db, чтобы
 * список колонок не расходился с Drizzle-схемой и init-db.
 */
let ensurePromise: Promise<void> | null = null;

export function ensureManualOrdersTable(): Promise<void> {
  if (!ensurePromise) {
    ensurePromise = (async () => {
      await db.run(sql.raw(MANUAL_ORDERS_CREATE_SQL));
      for (const migration of MANUAL_ORDERS_MIGRATIONS) {
        await db.run(sql.raw(migration)).catch(() => { /* колонка уже есть */ });
      }
    })().catch((e) => {
      ensurePromise = null;
      logger.error({ err: e }, "[manual-orders] table ensure failed");
      throw e;
    });
  }
  return ensurePromise;
}

/**
 * Отменяет ещё не забранные ботом ручные заявки. Вызывается при переключении
 * глобального режима с manual на semi_auto/auto: менять режим и оставлять
 * «висящий» ордер, который бот потом исполнит вне ручного режима, нельзя.
 */
export async function cancelPendingManualOrders(note = "cancelled"): Promise<number> {
  await ensureManualOrdersTable();
  const now = new Date().toISOString();
  const res = await db.run(sql`
    UPDATE manual_orders
       SET status = 'cancelled',
           note = COALESCE(note, ${note}),
           processed_at = ${now}
     WHERE status = 'pending'
  `);
  // Захваченную ботом заявку (например, уже стоящий на бирже лимит) нельзя
  // просто перевести в cancelled: бот должен сам снять биржевой ордер.
  // Поднимаем флаг отмены — потребитель увидит его в опросе и отменит вход.
  await db.run(sql`
    UPDATE manual_orders
       SET cancel_requested = 1
     WHERE status = 'claimed' AND cancel_requested = 0
  `);
  return Number((res as { rowsAffected?: number }).rowsAffected ?? 0);
}

/**
 * TTL ручных заявок (env MANUAL_ORDER_TTL_SEC — секунды; 0 или отсутствие
 * — выключено). Один и тот же источник, что и в sweepManualOrders ниже.
 */
export function manualOrderTtlSec(): number {
  try {
    return Math.max(0, Number(process.env.MANUAL_ORDER_TTL_SEC ?? "0") || 0);
  } catch {
    return 0;
  }
}

export const MANUAL_TTL_MIN_SEC = 60;
export const MANUAL_TTL_MAX_SEC = 7 * 24 * 3600;

/**
 * Эффективный TTL заявки: индивидуальный (сохранён в строке, например из
 * рекомендации Claude) важнее глобального env. Индивидуальный TTL хранится
 * в секундах; допустимый диапазон проверяется при создании.
 */
export function effectiveManualTtlSec(
  overrideSec: number | null | undefined,
  fallbackSec: number,
): number {
  if (overrideSec != null && Number.isFinite(overrideSec) && overrideSec > 0) {
    return overrideSec;
  }
  return fallbackSec;
}

/**
 * Время автоматической отмены заявки по TTL: created_at + TTL
 * (null, если TTL выключен или created_at неизвестен).
 * overrideSec — индивидуальный TTL заявки (если задан).
 */
export function manualOrderCancelAt(
  createdAtIso: string | null | undefined,
  overrideSec?: number | null,
): string | null {
  if (!createdAtIso) return null;
  const ttl = effectiveManualTtlSec(overrideSec, manualOrderTtlSec());
  if (!(ttl > 0)) return null;
  const t = Date.parse(createdAtIso);
  if (!Number.isFinite(t)) return null;
  return new Date(t + ttl * 1000).toISOString();
}

/**
 * TTL ожидания fill лимитного входа (env MANUAL_LIMIT_TTL_SEC — секунды;
 * 0 или отсутствие — выключено). Занятый лимитный вход отменяется ботом
 * через этот TTL от момента размещения ордера на бирже (claimed_at).
 */
export function manualLimitTtlSec(): number {
  try {
    return Math.max(0, Number(process.env.MANUAL_LIMIT_TTL_SEC ?? "0") || 0);
  } catch {
    return 0;
  }
}

/** Время отмены занятого лимитного входа по TTL: claimed_at + TTL. */
export function manualLimitCancelAt(
  claimedAtIso: string | null | undefined,
  overrideSec?: number | null,
): string | null {
  if (!claimedAtIso) return null;
  const ttl = effectiveManualTtlSec(overrideSec, manualLimitTtlSec());
  if (!(ttl > 0)) return null;
  const t = Date.parse(claimedAtIso);
  if (!Number.isFinite(t)) return null;
  return new Date(t + ttl * 1000).toISOString();
}

/**
 * Авто-отмена по времени (env MANUAL_ORDER_TTL_SEC — секунды; 0 или отсутствие
 * — выключено). Простые заявки (status pending) со старым created_at
 * переводятся в cancelled. Лимитные заявки, уже занятые ботом (claimed),
 * получают cancel_requested=1 — бот снимет биржевой лимит и зафиксирует
 * cancelled через ack.
 */
export async function sweepManualOrders(): Promise<void> {
  await ensureManualOrdersTable();
  const globalOrderTtl = manualOrderTtlSec();
  const globalLimitTtl = manualLimitTtlSec();
  const rows = await db.select().from(manualOrdersTable);
  const now = Date.now();
  const nowIso = new Date().toISOString();
  for (const row of rows) {
    const override = row.ttl_sec != null && row.ttl_sec > 0 ? Number(row.ttl_sec) : null;
    if (row.status === "pending") {
      const ttl = effectiveManualTtlSec(override, globalOrderTtl);
      if (!(ttl > 0)) continue;
      const created = Date.parse(row.created_at);
      if (!Number.isFinite(created) || created + ttl * 1000 > now) continue;
      await db
        .update(manualOrdersTable)
        .set({
          status: "cancelled",
          note: row.note ?? "cancelled: ttl",
          processed_at: nowIso,
        })
        .where(eq(manualOrdersTable.id, row.id));
    } else if (
      row.status === "claimed"
      && (row.order_type || "market") === "limit"
      && !row.cancel_requested
    ) {
      // Для занятого лимита отмена считается от claimed_at (как в боте и в
      // UI limit_cancel_at), а не от created_at. Индивидуальный TTL (например,
      // 1.5 ч из рекомендации Claude) перебивает глобальный env.
      const ttl = effectiveManualTtlSec(override, globalLimitTtl);
      if (!(ttl > 0)) continue;
      const claimed = Date.parse(row.claimed_at ?? row.created_at);
      if (!Number.isFinite(claimed) || claimed + ttl * 1000 > now) continue;
      // Уже поднятый флаг не переписываем каждые 5 секунд — иначе лишние
      // UPDATE'ы по всем старым claimed-лимитам на каждом тике sweep.
      await db
        .update(manualOrdersTable)
        .set({ cancel_requested: 1 })
        .where(eq(manualOrdersTable.id, row.id));
    }
  }
}

let sweepTimer: ReturnType<typeof setInterval> | null = null;

/** Запускает периодический sweep (MANUAL_ORDER_SWEEP_SEC сек, по умолчанию 5). */
export function startManualOrderSweep(): void {
  if (sweepTimer) return;
  const tick = () => { void sweepManualOrders().catch(() => {}); };
  tick();
  let sec = 5;
  try {
    sec = Math.max(1, Number(process.env.MANUAL_ORDER_SWEEP_SEC ?? "5") || 5);
  } catch {
    sec = 5;
  }
  const timer = setInterval(tick, sec * 1000);
  if (typeof (timer as { unref?: () => void }).unref === "function") {
    (timer as { unref?: () => void }).unref();
  }
  sweepTimer = timer;
}
