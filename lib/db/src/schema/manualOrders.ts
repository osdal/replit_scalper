import { sqliteTable, text, real, integer } from "drizzle-orm/sqlite-core";

// Единственный источник DDL: lazy-создание в routes/manual-orders.ts и init-db
// берут SQL отсюда, чтобы колонки не расходились с Drizzle-схемой.
export const MANUAL_ORDERS_CREATE_SQL = `CREATE TABLE IF NOT EXISTS manual_orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  symbol TEXT NOT NULL,
  side TEXT NOT NULL,
  volume_usd REAL NOT NULL,
  sl_pct REAL NOT NULL,
  tp_pct REAL NOT NULL,
  order_type TEXT NOT NULL DEFAULT 'market',
  limit_price REAL,
  status TEXT NOT NULL DEFAULT 'pending',
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  result TEXT,
  claim_token TEXT,
  created_at TEXT NOT NULL,
  claimed_at TEXT,
  processed_at TEXT,
  ttl_sec INTEGER,
  invalidation TEXT,
  invalidation_conditions TEXT
)`;

export const MANUAL_ORDERS_MIGRATIONS: string[] = [
  "ALTER TABLE manual_orders ADD COLUMN order_type TEXT NOT NULL DEFAULT 'market'",
  "ALTER TABLE manual_orders ADD COLUMN limit_price REAL",
  "ALTER TABLE manual_orders ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0",
  "ALTER TABLE manual_orders ADD COLUMN note TEXT",
  "ALTER TABLE manual_orders ADD COLUMN result TEXT",
  "ALTER TABLE manual_orders ADD COLUMN claim_token TEXT",
  "ALTER TABLE manual_orders ADD COLUMN claimed_at TEXT",
  "ALTER TABLE manual_orders ADD COLUMN processed_at TEXT",
  "ALTER TABLE manual_orders ADD COLUMN ttl_sec INTEGER",
  "ALTER TABLE manual_orders ADD COLUMN invalidation TEXT",
  "ALTER TABLE manual_orders ADD COLUMN invalidation_conditions TEXT",
];

export const manualOrdersTable = sqliteTable("manual_orders", {
  id:           integer("id").primaryKey({ autoIncrement: true }),
  symbol:       text("symbol").notNull(),
  side:         text("side").notNull(),           // LONG | SHORT
  volume_usd:   real("volume_usd").notNull(),     // notional position size in USDT
  sl_pct:       real("sl_pct").notNull(),         // e.g. 0.5 = 0.5%
  tp_pct:       real("tp_pct").notNull(),         // e.g. 1.0 = 1%
  order_type:   text("order_type").notNull().default("market"), // market|limit
  limit_price:  real("limit_price"),              // цена лимитного входа (только limit)
  status:       text("status").notNull().default("pending"), // pending|claimed|done|failed|cancelled
  cancel_requested: integer("cancel_requested").notNull().default(0), // 1 = попросили отменить claimed-заявку
  note:         text("note"),
  result:       text("result"),                   // JSON: entry/qty/trade_id/error
  claim_token:  text("claim_token"),
  created_at:   text("created_at").notNull(),
  claimed_at:   text("claimed_at"),
  processed_at: text("processed_at"),
  ttl_sec:      integer("ttl_sec"),              // индивидуальный TTL отмены (сек), null = глобальный env
  invalidation: text("invalidation"),            // текстовое условие отмены от Claude (для UI)
  invalidation_conditions: text("invalidation_conditions"), // JSON: [{type, timeframe, price}]
});

export type ManualOrderRow = typeof manualOrdersTable.$inferSelect;
