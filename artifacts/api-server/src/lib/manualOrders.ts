import { db, MANUAL_ORDERS_CREATE_SQL, MANUAL_ORDERS_MIGRATIONS } from "@workspace/db";
import { sql } from "drizzle-orm";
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
  return Number((res as { rowsAffected?: number }).rowsAffected ?? 0);
}
