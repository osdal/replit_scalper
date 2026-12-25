import type { ManualOrder } from "../hooks/useApi";

/**
 * Граница отмены лимитного ручного ордера — та же формула, что в
 * bot/main.py::_limit_cancel_check:
 *   LONG  — отмена, если рыночная цена <= limit * (1 - sl_pct/100);
 *   SHORT — отмена, если рыночная цена >= limit * (1 - tp_pct/100).
 */
export function manualOrderCancelPrice(o: ManualOrder): number | null {
  if (o.order_type !== "limit" || o.limit_price == null) return null;
  return o.side === "LONG"
    ? o.limit_price * (1 - o.sl_pct / 100)
    : o.limit_price * (1 - o.tp_pct / 100);
}

/**
 * Самое раннее время автоматической отмены по TTL:
 * min(created_at + MANUAL_ORDER_TTL_SEC, claimed_at + MANUAL_LIMIT_TTL_SEC).
 * Сравниваем по Date.parse, а не по строке, чтобы не зависеть от формата зоны.
 */
export function manualOrderCancelDeadline(
  o: Pick<ManualOrder, "cancel_at" | "limit_cancel_at"> | null | undefined,
): string | null {
  if (!o) return null;
  let best: string | null = null;
  let bestMs = Infinity;
  for (const raw of [o.cancel_at, o.limit_cancel_at]) {
    if (!raw) continue;
    const ms = Date.parse(raw);
    if (!Number.isFinite(ms) || ms >= bestMs) continue;
    bestMs = ms;
    best = raw;
  }
  return best;
}
