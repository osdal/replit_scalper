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
