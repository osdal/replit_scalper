import type { ManualInvalidationCondition, ManualOrder } from "../hooks/useApi";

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
 * min(created_at + TTL, claimed_at + TTL), где TTL — индивидуальный для
 * ордера (если задан при создании) либо глобальный MANUAL_ORDER_TTL_SEC /
 * MANUAL_LIMIT_TTL_SEC. Сравниваем по Date.parse, а не по строке.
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

// ── Время отмены из рекомендации Claude ───────────────────────────────────

export const MANUAL_CANCEL_AFTER_MIN_SEC = 60;
export const MANUAL_CANCEL_AFTER_MAX_SEC = 7 * 24 * 3600;

export function clampManualCancelAfterSec(sec: number | null | undefined): number | null {
  if (sec == null || !Number.isFinite(sec)) return null;
  const n = Math.round(sec);
  if (n < MANUAL_CANCEL_AFTER_MIN_SEC || n > MANUAL_CANCEL_AFTER_MAX_SEC) return null;
  return n;
}

function unitToSec(unit: string): number | null {
  const u = unit.trim().toLowerCase().replace(/\.$/, "");
  if (/^(?:м|мин|минута|минуты|минут|минуту|m|min|mins|minute|minutes)$/.test(u)) return 60;
  if (/^(?:ч|час|часа|часов|часу|часы|h|hr|hrs|hour|hours)$/.test(u)) return 3600;
  if (/^(?:д|дн|дня|дней|дни|сутки|суток|d|day|days)$/.test(u)) return 86400;
  return null;
}

function normalizeTimeText(text: string): string {
  return text
    .toLowerCase()
    .replace(/ё/g, "е")
    .replace(/[–—−]/g, "-")
    .replace(/(\d),(\d)/g, "$1.$2");
}

const TIME_PREFIX = "(?:^|[^0-9а-яa-z.,])";
const TIME_UNIT = "(?:минуты|минута|минут|минуту|мин|м|minutes|minute|mins|min|m|часов|часа|часу|час|часы|ч|hours|hour|hrs|hr|h|дней|дня|дни|дн|суток|сутки|days|day|d)";
const HOUR_UNIT = "(?:часов|часа|часу|час|часы|ч|hours|hour|hrs|hr|h)";
const MIN_UNIT = "(?:минуты|минута|минут|минуту|мин|м|minutes|minute|mins|min|m)";

/**
 * Разбирает рекомендуемое время ожидания лимита из текста вроде
 * «1-2 часа» (берётся середина диапазона — 1.5 ч), «90 минут», «2h»,
 * «полтора часа», «1 ч 30 мин» → секунды. Возвращает null, если времени нет
 * или оно вне допустимого диапазона [1 мин; 7 дней].
 */
export function parseManualCancelAfterText(raw: string): number | null {
  if (!raw) return null;
  const text = normalizeTimeText(raw);

  const wordPatterns: Array<[RegExp, number]> = [
    [new RegExp(`${TIME_PREFIX}(?:полчаса|пол\\s+часа|half\\s+an?\\s+hour)(?![а-яa-z])`, "i"), 1800],
    [new RegExp(`${TIME_PREFIX}(?:один|одну|an?|one)\\s*(?:час|hour)(?![а-яa-z])`, "i"), 3600],
    [new RegExp(`${TIME_PREFIX}(?:два|две|two)\\s*(?:часа|часов|hours?)(?![а-яa-z])`, "i"), 2 * 3600],
    [new RegExp(`${TIME_PREFIX}(?:три|three)\\s*(?:часа|часов|hours?)(?![а-яa-z])`, "i"), 3 * 3600],
    [new RegExp(`${TIME_PREFIX}(?:четыре|four)\\s*(?:часа|часов|hours?)(?![а-яa-z])`, "i"), 4 * 3600],
    [new RegExp(`${TIME_PREFIX}(?:полтора|полторы)\\s*(?:часа|часов)(?![а-яa-z])`, "i"), 1.5 * 3600],
  ];
  for (const [re, sec] of wordPatterns) {
    if (re.test(text)) return clampManualCancelAfterSec(sec);
  }

  // Диапазон «1-2 часа» / «от 1 до 2 часов» / «1 to 2 hours» → середина.
  const rangeRe = new RegExp(
    `${TIME_PREFIX}(?:от\\s+)?(\\d+(?:\\.\\d+)?)\\s*(?:-|до|to|or)\\s*(\\d+(?:\\.\\d+)?)\\s*(${TIME_UNIT})(?![а-яa-z])`,
    "i",
  );
  const rm = rangeRe.exec(text);
  if (rm) {
    const unitSec = unitToSec(rm[3]);
    if (unitSec != null) {
      const avg = (Number(rm[1]) + Number(rm[2])) / 2;
      return clampManualCancelAfterSec(avg * unitSec);
    }
  }

  // Составное «1 ч 30 мин».
  const compoundRe = new RegExp(
    `${TIME_PREFIX}(\\d+)\\s*${HOUR_UNIT}\\s*(\\d+)\\s*${MIN_UNIT}(?![а-яa-z])`,
    "i",
  );
  const cm = compoundRe.exec(text);
  if (cm) {
    return clampManualCancelAfterSec(Number(cm[1]) * 3600 + Number(cm[2]) * 60);
  }

  // Одиночное «2 часа», «90 минут», «1.5 ч», «2h».
  const singleRe = new RegExp(
    `${TIME_PREFIX}(\\d+(?:\\.\\d+)?)\\s*(${TIME_UNIT})(?![а-яa-z])`,
    "i",
  );
  const sm = singleRe.exec(text);
  if (sm) {
    const unitSec = unitToSec(sm[2]);
    if (unitSec != null) return clampManualCancelAfterSec(Number(sm[1]) * unitSec);
  }

  // «через час» / «within an hour» без числа.
  if (new RegExp(`${TIME_PREFIX}(?:час|hour)(?![а-яa-z])`, "i").test(text)) {
    return 3600;
  }
  return null;
}

// Только слова именно про отмену/ожидание/срок — «лимит» или «limit» сами
// по себе рядом с «5m график» давали бы ложный TTL.
const CANCEL_HINT_RE =
  /(?:отмен|cancel|не\s+испол|ожида|жд[её]м|ждать|wait|fill|ttl|expir|истеч|срок|лимитн[а-я]*\s+(?:вход|заявк|ордер))/i;

/**
 * Ищет рекомендацию времени отмены в свободном ответе Claude (без явного
 * поля): разбирает только предложения со словами про отмену/ожидание/срок,
 * чтобы не принять таймфрейм или цену за TTL.
 */
export function parseManualCancelAfterHint(raw: string): number | null {
  if (!raw) return null;
  const chunks = raw.split(/\n|[.!?](?=\s|$)|;/);
  for (const chunk of chunks) {
    if (!CANCEL_HINT_RE.test(chunk)) continue;
    const found = parseManualCancelAfterText(chunk);
    if (found != null) return found;
  }
  return null;
}

/** «1 ч 30 мин», «30 мин», «2 ч» — для подписи рекомендации в UI. */
export function formatDurationSec(sec: number): string {
  const totalMin = Math.max(1, Math.round(sec / 60));
  const hours = Math.floor(totalMin / 60);
  const mins = totalMin % 60;
  if (hours <= 0) return `${mins} мин`;
  if (mins === 0) return `${hours} ч`;
  return `${hours} ч ${mins} мин`;
}

// ── Invalidation conditions из рекомендации Claude ─────────────────────────

export const MANUAL_INVALIDATION_TIMEFRAMES = [
  "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d",
] as const;

export type ManualInvalidationType =
  | "close_below"
  | "close_above"
  | "price_below"
  | "price_above";

function normalizeInvalidationType(v: unknown): ManualInvalidationType | null {
  const raw = String(v ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (!raw) return null;
  if (["close_below", "candle_close_below", "close_under", "below_close"].includes(raw)) return "close_below";
  if (["close_above", "candle_close_above", "close_over", "above_close"].includes(raw)) return "close_above";
  if (["price_below", "price_under", "market_price_below", "current_price_below", "below"].includes(raw)) return "price_below";
  if (["price_above", "price_over", "market_price_above", "current_price_above", "above"].includes(raw)) return "price_above";
  return null;
}

function normalizeInvalidationTimeframe(v: unknown): string | null {
  const raw = String(v ?? "").trim().toLowerCase();
  if (!raw) return null;
  return (MANUAL_INVALIDATION_TIMEFRAMES as readonly string[]).includes(raw) ? raw : null;
}

function parseInvalidationPrice(v: unknown): number | null {
  let n: number;
  if (typeof v === "number") n = v;
  else if (typeof v === "string") {
    const cleaned = v.trim().replace(/[\s\u00a0$]/g, "").replace(",", ".");
    if (!cleaned) return null;
    n = Number(cleaned);
  } else return null;
  return Number.isFinite(n) && n > 0 ? n : null;
}

function conditionKey(c: ManualInvalidationCondition): string {
  return `${c.type}|${c.timeframe ?? ""}|${c.price}`;
}

function dedupeInvalidationConditions(list: ManualInvalidationCondition[]): ManualInvalidationCondition[] {
  const seen = new Set<string>();
  const out: ManualInvalidationCondition[] = [];
  for (const c of list) {
    const key = conditionKey(c);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(c);
    if (out.length >= 8) break;
  }
  return out;
}

/**
 * Нормализует структурированные условия отмены лимитного ордера из ответа
 * Claude (`invalidation_conditions`). Принимает массив объектов или JSON-строку;
 * некорректные/неполные элементы отбрасываются. Формат условия:
 *   { type: "close_below"|"close_above"|"price_below"|"price_above",
 *     timeframe: "15m"|null, price: 30.60 }
 */
export function normalizeManualInvalidationConditions(raw: unknown): ManualInvalidationCondition[] {
  let value = raw;
  if (typeof value === "string") {
    const s = value.trim();
    if (!s) return [];
    try {
      value = JSON.parse(s);
    } catch {
      return [];
    }
  }
  if (value && typeof value === "object" && !Array.isArray(value)) {
    value = [value];
  }
  if (!Array.isArray(value)) return [];
  const out: ManualInvalidationCondition[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const obj = item as Record<string, unknown>;
    const type = normalizeInvalidationType(obj.type ?? obj.kind ?? obj.condition ?? obj.operator);
    if (!type) continue;
    const price = parseInvalidationPrice(obj.price ?? obj.level ?? obj.value);
    if (price == null) continue;
    if (type === "close_below" || type === "close_above") {
      const timeframe = normalizeInvalidationTimeframe(obj.timeframe ?? obj.tf ?? obj.interval);
      if (!timeframe) continue;
      out.push({ type, timeframe, price });
    } else {
      out.push({ type, timeframe: null, price });
    }
  }
  return dedupeInvalidationConditions(out);
}

/**
 * Запасной разбор текстового `invalidation` (если Claude не вернул
 * структурированные поля). Понимает формулировки вроде:
 *   «закрытие 15m ниже 30.60»
 *   «уход цены выше 31.20»
 *   «close above 31.2 on 1h / price below 30.4»
 * Таймфрейм обязателен только для условия закрытия свечи.
 */
export function parseManualInvalidationText(raw: string): ManualInvalidationCondition[] {
  if (!raw) return [];
  const text = raw
    .toLowerCase()
    .replace(/ё/g, "е")
    .replace(/[–—−]/g, "-");
  const tfAlt = MANUAL_INVALIDATION_TIMEFRAMES.join("|");
  const num = "(\\d+(?:[.,]\\d+)?)";
  const out: ManualInvalidationCondition[] = [];
  const toPrice = (s: string) => parseInvalidationPrice(s.replace(",", "."));

  const collect = (
    re: RegExp,
    type: ManualInvalidationType,
    opts: { priceGroup: number; tfGroup?: number },
  ) => {
    re.lastIndex = 0;
    let m: RegExpExecArray | null;
    while ((m = re.exec(text)) !== null) {
      const price = toPrice(m[opts.priceGroup] ?? "");
      if (price == null) continue;
      if (type === "close_below" || type === "close_above") {
        const tf = normalizeInvalidationTimeframe(m[opts.tfGroup ?? -1]);
        if (!tf) continue;
        out.push({ type, timeframe: tf, price });
      } else {
        out.push({ type, timeframe: null, price });
      }
      if (m[0].length === 0) re.lastIndex++;
    }
    return out;
  };

  const closeSubject = "(?:закрыти[еяйю]\\w*|закрыться|close[ds]?|candle\\s+close)";
  const closeBetween = "(?:свечи|candle)?\\s*(?:на\\s+)?(?:(" + tfAlt + ")\\b)?[^.;,\\n]{0,25}?";
  collect(
    new RegExp(`${closeSubject}\\s*${closeBetween}(?:ниже|под|below|under)\\s*\\$?${num}`, "gi"),
    "close_below",
    { priceGroup: 2, tfGroup: 1 },
  );
  collect(
    new RegExp(`${closeSubject}\\s*${closeBetween}(?:выше|над|above|over)\\s*\\$?${num}`, "gi"),
    "close_above",
    { priceGroup: 2, tfGroup: 1 },
  );

  // Price-условия требуют слов про цену, чтобы «закрытие 1h выше …» не
  // превращалось в price_above.
  const priceSubject = "(?:уход\\w*\\s+цен[ыа]|цен[аы]|price)";
  collect(
    new RegExp(`${priceSubject}\\s*(?:выше|над|above|over)\\s*\\$?${num}`, "gi"),
    "price_above",
    { priceGroup: 1 },
  );
  collect(
    new RegExp(`${priceSubject}\\s*(?:ниже|под|below|under)\\s*\\$?${num}`, "gi"),
    "price_below",
    { priceGroup: 1 },
  );

  // Возможные дубли от перекрывающихся фраз (например, «цена выше …»)
  // схлопываем; порядок сохраняем.
  return dedupeInvalidationConditions(out);
}

function fmtConditionPrice(n: number): string {
  if (Number.isInteger(n)) return String(n);
  return String(Number(n.toFixed(8)));
}

export function formatManualInvalidationCondition(c: ManualInvalidationCondition): string {
  const px = `$${fmtConditionPrice(c.price)}`;
  switch (c.type) {
    case "close_below": return `закрытие ${c.timeframe} ниже ${px}`;
    case "close_above": return `закрытие ${c.timeframe} выше ${px}`;
    case "price_below": return `цена ниже ${px}`;
    case "price_above": return `цена выше ${px}`;
  }
}

export function formatManualInvalidationConditions(list: ManualInvalidationCondition[]): string {
  return list.map(formatManualInvalidationCondition).join(" или ");
}
