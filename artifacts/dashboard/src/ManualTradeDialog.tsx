import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Copy,
  Download,
  Maximize2,
  Minimize2,
  RefreshCw,
  Share2,
  Sparkles,
  TrendingDown,
  TrendingUp,
  X,
} from "lucide-react";
import { Button } from "./components/ui/button";
import { Badge } from "./components/ui/badge";
import {
  analyzeManualOrderAi,
  cancelManualOrder,
  createManualOrder,
  fetchBot,
  fetchManualOrder,
  fetchMarketCandles,
  fetchTickerPrice,
  fetchTrades,
  type ManualAiProvider,
  type ManualInvalidationCondition,
  type ManualOrder,
  type ManualOrderSide,
  type ManualOrderType,
  type MarketCandle,
  type MarketCandlesResponse,
  type MarketTimeframe,
} from "./hooks/useApi";
import { fmtKyivShort } from "./lib/kyivTime";
import {
  clampManualCancelAfterSec,
  formatDurationSec,
  formatManualInvalidationConditions,
  manualOrderCancelDeadline,
  normalizeManualInvalidationConditions,
  parseManualCancelAfterHint,
  parseManualCancelAfterText,
  parseManualInvalidationText,
} from "./lib/manualOrders";

const TIMEFRAMES: MarketTimeframe[] = ["5m", "15m", "1h", "4h", "1d"];
const DEFAULT_SL_PCT = 0.5;
const DEFAULT_TP_PCT = 1.0;
const DEFAULT_VOLUME_USD = 10;
const MANUAL_UI_KEY = "manual_trade_dialog_ui_v1";
const MANUAL_IMAGE_KEY = "manual_trade_dialog_image_v1";
const MANUAL_SCROLL_KEY = "manual_trade_dialog_scroll_v1";
const MANUAL_AI_API_KEY = "manual_trade_ai_api_v1";

// Настройки автоматического бесплатного API-разбора (параллельно ручному
// Claude web). Модель можно изменить; ключ хранится только в localStorage
// браузера и не попадает в репозиторий/логи.
const AI_API_PROVIDER_INFO: Record<ManualAiProvider, { label: string; defaultModel: string }> = {
  gemini: { label: "Gemini (Google AI Studio)", defaultModel: "gemini-flash-lite-latest" },
  openrouter: { label: "OpenRouter (free vision)", defaultModel: "google/gemma-3-27b-it:free" },
  groq: { label: "Groq (vision)", defaultModel: "meta-llama/llama-4-scout-17b-16e-instruct" },
};

interface ManualAiApiSettings {
  provider: ManualAiProvider;
  model: string;
  apiKey: string;
}

function loadManualAiApiSettings(): ManualAiApiSettings {
  const fallback: ManualAiApiSettings = {
    provider: "gemini",
    model: AI_API_PROVIDER_INFO.gemini.defaultModel,
    apiKey: "",
  };
  try {
    const raw = storageGet(MANUAL_AI_API_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as Partial<ManualAiApiSettings> | null;
    if (!parsed || typeof parsed !== "object") return fallback;
    const provider = parsed.provider === "gemini"
      || parsed.provider === "openrouter"
      || parsed.provider === "groq"
      ? parsed.provider
      : fallback.provider;
    return {
      provider,
      model: typeof parsed.model === "string" && parsed.model.trim()
        ? parsed.model
        : AI_API_PROVIDER_INFO[provider].defaultModel,
      apiKey: typeof parsed.apiKey === "string" ? parsed.apiKey : "",
    };
  } catch {
    return fallback;
  }
}

interface OpenTradeRow {
  id: number;
  symbol?: string | null;
  direction?: string | null;
  entry_price?: number | null;
  qty?: number | null;
  sl_price?: number | null;
  tp1_price?: number | null;
  tp2_price?: number | null;
  is_open?: boolean | number | null;
  status?: string | null;
  exit_reason?: string | null;
  entry_time?: string | null;
  preset?: string | null;
  chain_depth?: number | null;
  cycle_pnl?: number | null;
}

interface BotPositionRow {
  direction?: string | null;
  entry_price?: number | null;
  sl_price?: number | null;
  tp1_price?: number | null;
  tp2_price?: number | null;
  remaining_qty?: number | null;
  tp1_hit?: boolean | null;
}

function positivePrice(v: unknown): number | null {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : null;
}

function isOpenTrade(t: OpenTradeRow): boolean {
  const open = t.is_open === true || Number(t.is_open) === 1;
  const status = String(t.status ?? "").toLowerCase();
  return open && status !== "rejected" && status !== "closed";
}

/** Позиция бота относится к той же ноге, что и открытая строка trades. */
function positionMatchesTrade(pos: BotPositionRow | null, trade: OpenTradeRow): boolean {
  if (!pos) return false;
  const pd = String(pos.direction ?? "").toUpperCase();
  const td = String(trade.direction ?? "").toUpperCase();
  if (!pd || pd !== td) return false;
  const pe = Number(pos.entry_price ?? 0);
  const te = Number(trade.entry_price ?? 0);
  if (!(pe > 0) || !(te > 0)) return false;
  return Math.abs(pe - te) <= Math.max(Math.abs(te) * 1e-4, 1e-9);
}

function parseBotPosition(raw: unknown): BotPositionRow | null {
  if (!raw) return null;
  let obj: unknown = raw;
  if (typeof obj === "string") {
    try { obj = JSON.parse(obj); } catch { return null; }
  }
  if (typeof obj !== "object" || obj === null) return null;
  return obj as BotPositionRow;
}

/** Отпечаток активной ноги: меняется при reverse (direction/entry/SL/TP/qty/нога). */
function tradeLegSignature(t: OpenTradeRow | null): string | null {
  if (!t) return null;
  return [
    t.id,
    t.direction ?? "",
    t.entry_price ?? "",
    t.qty ?? "",
    t.sl_price ?? "",
    t.tp1_price ?? "",
    t.tp2_price ?? "",
    t.status ?? "",
    t.chain_depth ?? "",
    t.entry_time ?? "",
    t.cycle_pnl ?? "",
  ].join("|");
}

function fmtPrice(n: number | null | undefined, digits?: number): string {
  if (n == null || !Number.isFinite(n)) return "—";
  const abs = Math.abs(n);
  const d = digits ?? (abs >= 1000 ? 2 : abs >= 1 ? 4 : abs >= 0.01 ? 5 : 6);
  return n.toFixed(d);
}

function fmtMoney(n: number | null | undefined, digits = 2): string {
  if (n == null || !Number.isFinite(n)) return "—";
  return `${n >= 0 ? "+" : ""}${n.toFixed(digits)}`;
}

function parsePositive(raw: string): number | null {
  const n = Number(String(raw).replace(",", "."));
  return Number.isFinite(n) && n > 0 ? n : null;
}

function trendStrengthInfo(adx: number | null): { label: string; cls: string } {
  if (adx == null || !Number.isFinite(adx)) {
    return { label: "нет данных", cls: "border-zinc-700 bg-zinc-800 text-zinc-400" };
  }
  if (adx >= 40) {
    return { label: "очень сильный тренд", cls: "border-emerald-500/40 bg-emerald-500/15 text-emerald-300" };
  }
  if (adx >= 25) {
    return { label: "сильный тренд", cls: "border-sky-500/40 bg-sky-500/15 text-sky-300" };
  }
  if (adx >= 20) {
    return { label: "формирующийся тренд", cls: "border-amber-500/40 bg-amber-500/15 text-amber-300" };
  }
  return { label: "слабый тренд / флэт", cls: "border-zinc-700 bg-zinc-800 text-zinc-400" };
}

function friendlyError(e: unknown): string {
  const raw = e instanceof Error ? e.message : String(e);
  const idx = raw.indexOf("{");
  if (idx >= 0) {
    try {
      const parsed = JSON.parse(raw.slice(idx));
      if (parsed && typeof parsed === "object" && "error" in parsed) {
        return String((parsed as { error?: unknown }).error ?? raw);
      }
    } catch {
      // ignore
    }
  }
  return raw.replace(/^API\s+\d+:\s*/i, "") || "Ошибка запроса";
}

// ── Pure-SVG candlestick chart ──────────────────────────────────────────────

const VIEW_W = 920;
const VIEW_H = 400;
const PAD_L = 64;
const PAD_R = 14;
const PRICE_TOP = 16;
const PRICE_BOTTOM = 286;
const VOL_TOP = 306;
const VOL_BOTTOM = 378;

// ── AI semi-auto helpers (free: local screenshot + prompt, manual Claude chat) ──

type AiDirection = "LONG" | "SHORT" | "WAIT";
type AiOrderType = "market" | "limit";

interface AiRecommendation {
  direction: AiDirection;
  orderType: AiOrderType | null;
  entry: number | null;
  limitPrice: number | null;
  sl: number | null;
  tp: number | null;
  confidence: number | null;
  reason: string;
  invalidation: string;
  invalidationConditions: ManualInvalidationCondition[];
  cancelAfterSec: number | null;
}

interface AiPromptParams {
  symbol: string;
  timeframe: MarketTimeframe;
  currentPrice: number | null;
  candles: MarketCandle[];
  indicators: MarketCandlesResponse["indicators"] | null;
  tfSummaries: Array<{
    timeframe: MarketTimeframe;
    indicators: MarketCandlesResponse["indicators"] | null;
    lastClose: number | null;
  }>;
}

function buildAiPrompt({ symbol, timeframe, currentPrice, candles, indicators, tfSummaries }: AiPromptParams): string {
  const last = candles[candles.length - 1] ?? null;
  const fmt = (v: number | null | undefined) => (v != null && Number.isFinite(v) ? fmtPrice(v) : "—");
  const adx = indicators?.adx ?? null;
  const trendLabel = trendStrengthInfo(adx).label;
  const tfLines = tfSummaries
    .filter((t) => t.timeframe !== timeframe)
    .map((t) => {
      const ind = t.indicators;
      const adxText = ind?.adx != null ? `${ind.adx.toFixed(1)} (${trendStrengthInfo(ind.adx).label})` : "—";
      return `- ${t.timeframe}: цена $${fmt(t.lastClose)}, ADX ${adxText}, EMA20 $${fmt(ind?.last_ema20)}, EMA50 $${fmt(ind?.last_ema50)}`;
    });
  const lines = [
    "Ты — опытный трейдер-аналитик. Проанализируй скриншот моего графика и дай конкретную рекомендацию по сделке.",
    "",
    `Пара: ${symbol}`,
    `Таймфрейм графика: ${timeframe}`,
    `Текущая цена (mark price): $${fmt(currentPrice)}`,
    "",
    `Данные по графику (${timeframe}):`,
    `- ADX: ${adx != null ? adx.toFixed(1) : "—"} — ${trendLabel}`,
    `- EMA20: $${fmt(indicators?.last_ema20)} / EMA50: $${fmt(indicators?.last_ema50)}`,
    `- Bollinger(20,2): upper $${fmt(indicators?.last_bb_upper)} / middle $${fmt(indicators?.last_bb_middle)} / lower $${fmt(indicators?.last_bb_lower)}`,
    last
      ? `- Последняя свеча: O $${fmt(last.open)} · H $${fmt(last.high)} · L $${fmt(last.low)} · C $${fmt(last.close)} · V ${Math.round(last.volume)}`
      : "- Последняя свеча: нет данных",
  ];
  if (tfLines.length > 0) {
    lines.push("", "Числовой контекст по другим таймфреймам:", ...tfLines);
  }
  lines.push(
    "",
    "На скриншоте: свечи, EMA20 (голубая), EMA50 (фиолетовая), Bollinger (жёлтые полосы и серая средняя), объёмы. Это чистый график без моих линий SL/TP и лимитов.",
    "",
    "Что нужно:",
    "1. Направление: LONG (покупка), SHORT (продажа) или WAIT (входить не стоит).",
    "2. Тип ордера order_type: market (вход сразу по текущей цене) или limit (отложенный вход по цене entry).",
    "3. Конкретные абсолютные цены: entry (точка входа), sl (стоп-лосс), tp (тейк-профит).",
    "4. Для limit цена entry должна быть конкретной ценой лимита. Для market entry может совпадать с текущей ценой.",
    "5. Уровни должны соответствовать видимой структуре графика и цене входа. Для LONG: sl < entry < tp. Для SHORT: tp < entry < sl.",
    "6. Если входить не стоит — direction WAIT, order_type/entry/sl/tp null.",
    "7. Для лимитного ордера укажи в поле cancel_after рекомендуемое время ожидания исполнения до отмены — строкой вроде \"30 минут\", \"1-2 часа\" или \"90 минут\". Если за это время лимит не исполнится, ордер отменят. Если не уверен — \"30 минут\". Для market поле cancel_after не используется.",
    "8. Для лимитного ордера обязательно заполни поле invalidation (краткое текстовое условие отмены до исполнения) и поле invalidation_conditions — массив структурированных условий отмены. Каждое условие — объект строго вида {\"type\":\"...\",\"timeframe\":\"...\"|null,\"price\":число}. Допустимые type:",
    "   • close_below — закрытие свечи таймфрейма timeframe ниже price (timeframe обязателен);",
    "   • close_above — закрытие свечи таймфрейма timeframe выше price (timeframe обязателен);",
    "   • price_below — текущая рыночная цена ниже/равна price (timeframe: null);",
    "   • price_above — текущая рыночная цена выше/равна price (timeframe: null).",
    "   Таймфрейм для close_* — строка из: 5m, 15m, 1h, 4h, 1d. price — абсолютная цена числом (не строкой и не процентом). Пример: «закрытие 15m ниже 30.60» → {\"type\":\"close_below\",\"timeframe\":\"15m\",\"price\":30.60}; «уход цены выше 31.20 без касания лимита» → {\"type\":\"price_above\",\"timeframe\":null,\"price\":31.20}.",
    "9. В invalidation_conditions указывай только дополнительные причины отмены ещё не исполненного лимита. Не дублируй в них SL/TP — они уже заданы в полях sl и tp. Если условий отмены нет, для market/WAIT или пустого списка верни invalidation_conditions: [].",
    "",
    "Ответь СТРОГО одним JSON без markdown и без пояснений вокруг:",
    '{"direction":"LONG|SHORT|WAIT","order_type":"market|limit|null","entry":123.45,"sl":120.0,"tp":130.0,"confidence":0.0,"reason":"кратко почему","invalidation":"до исполнения: закрытие 15m ниже 120.5 или цена выше 130.0","invalidation_conditions":[{"type":"close_below","timeframe":"15m","price":120.5},{"type":"price_above","timeframe":null,"price":130.0}],"cancel_after":"1-2 часа"}',
    "Числа — обычные числа (не строки и не проценты). confidence — от 0 до 1.",
  );
  return lines.join("\n");
}

function extractJsonBlock(text: string): string | null {
  const start = text.indexOf("{");
  if (start < 0) return null;
  let depth = 0;
  let inString = false;
  let escaped = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (inString) {
      if (escaped) escaped = false;
      else if (ch === "\\") escaped = true;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === '"') inString = true;
    else if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return text.slice(start, i + 1);
    }
  }
  return null;
}

function toAiNumber(v: unknown): number | null {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v !== "string") return null;
  let s = v.trim().replace(/[\s\u00a0$]/g, "");
  if (s === "") return null;
  if (s.includes(",") && s.includes(".")) s = s.replace(/,/g, "");
  else s = s.replace(",", ".");
  const n = Number(s);
  return Number.isFinite(n) ? n : null;
}

function normalizeAiDirection(v: unknown): AiDirection | null {
  const raw = String(v ?? "").trim().toUpperCase();
  if (!raw) return null;
  if (["LONG", "BUY", "UP", "БЫЧИЙ", "ПОКУПКА", "ЛОНГ"].includes(raw)) return "LONG";
  if (["SHORT", "SELL", "DOWN", "МЕДВЕЖИЙ", "ПРОДАЖА", "ШОРТ"].includes(raw)) return "SHORT";
  if (["WAIT", "NONE", "NO_TRADE", "NO TRADE", "HOLD", "FLAT", "ЖДАТЬ", "НЕТ"].includes(raw)) return "WAIT";
  if (raw.includes("WAIT") || raw.includes("ЖДАТЬ") || raw.includes("ВОЗДЕРЖ")) return "WAIT";
  if (raw.includes("LONG") || raw.includes("BUY") || raw.includes("ПОКУП") || raw.includes("ЛОНГ")) return "LONG";
  if (raw.includes("SHORT") || raw.includes("SELL") || raw.includes("ПРОДАЖ") || raw.includes("ШОРТ")) return "SHORT";
  return null;
}

function normalizeAiOrderType(v: unknown): AiOrderType | null {
  const raw = String(v ?? "").trim().toLowerCase();
  if (!raw) return null;
  if (["limit", "limit_order", "лимит", "лимитный", "лимитная", "отложенный"].includes(raw)) return "limit";
  if (["market", "market_order", "mkt", "рынок", "рыночный", "рыночная", "рыночная заявка", "по рынку"].includes(raw)) {
    return "market";
  }
  if (raw.includes("limit") || raw.includes("лимит") || raw.includes("отложен")) return "limit";
  if (raw.includes("market") || raw.includes("рын") || raw.includes("mkt")) return "market";
  return null;
}

function parseAiPlainText(raw: string): { rec: AiRecommendation | null; error: string | null } {
  const upper = raw.toUpperCase();
  let direction: AiDirection | null = null;
  if (/\b(WAIT|HOLD|FLAT|ЖДАТЬ|ВОЗДЕРЖАТЬСЯ)\b/.test(upper) || /НЕ\s+ВХОДИТЬ/.test(upper)) {
    direction = "WAIT";
  } else {
    const isLong = /\b(LONG|BUY|ПОКУПКА|ЛОНГ|БЫЧИЙ)\b/.test(upper);
    const isShort = /\b(SHORT|SELL|ПРОДАЖА|ШОРТ|МЕДВЕЖИЙ)\b/.test(upper);
    if (isLong && !isShort) direction = "LONG";
    else if (isShort && !isLong) direction = "SHORT";
  }
  if (!direction) {
    return {
      rec: null,
      error: "В ответе не найден JSON, и не удалось определить направление (LONG/SHORT/WAIT). Попросите Claude ответить строго JSON по схеме из промпта.",
    };
  }
  const num = "([0-9]+(?:[.,][0-9]+)?)";
  const findLabeled = (labels: string): number | null => {
    const re = new RegExp(
      `(?:^|[^A-Za-zА-Яа-я])(?:${labels})[^0-9\\n]{0,20}${num}(?![\\s]*%)`,
      "i",
    );
    const m = raw.match(re);
    if (!m) return null;
    const n = toAiNumber(m[1]);
    return n != null && n > 0 ? n : null;
  };
  const sl = findLabeled("стоп[- ]?лосс|стоп|stop[- ]?loss|stop|sl_price|slprice|sl");
  const tp = findLabeled("тейк[- ]?профит|тейк|take[- ]?profit|take|tp_price|tpprice|tp1|tp");
  const entry = findLabeled("цена\\s+входа|точка\\s+входа|entry_price|entryprice|вход|entry");
  const limitPrice = findLabeled("цена\\s+лимита|лимитная\\s+цена|limit\\s+price|limit_price|limitprice");
  const typeLabeled = raw.match(
    /(?:тип\s+ордера|тип\s+заявки|order[_ ]?type)\s*[:=\-—]?\s*[*`"' ]*(лимит\w*|limit\w*|рынок|рыночн\w*|market\w*)/i,
  );
  let orderType = normalizeAiOrderType(typeLabeled?.[1] ?? null);
  if (!orderType && direction !== "WAIT") {
    const hasLimit = /(?:^|[^A-Za-zА-Яа-я])(?:лимит\w*|limit\w*)/i.test(raw);
    const hasMarket = /(?:^|[^A-Za-zА-Яа-я])(?:рынок|рыночн\w*|market\w*|по\s+рынку)/i.test(raw);
    if (hasLimit && !hasMarket) orderType = "limit";
    else if (hasMarket && !hasLimit) orderType = "market";
  }
  if (direction !== "WAIT" && (sl == null || tp == null)) {
    return {
      rec: null,
      error:
        "В ответе не найден JSON, а в тексте не удалось найти абсолютные цены SL/TP. " +
        "Попросите Claude ответить строго JSON по схеме из промпта.",
    };
  }
  if (direction !== "WAIT" && orderType === "limit" && (limitPrice ?? entry) == null) {
    return {
      rec: null,
      error:
        "Claude выбрал лимитный ордер, но в ответе нет цены лимита/entry. " +
        "Попросите указать конкретную цену входа.",
    };
  }
  const reason = raw.replace(/\s+/g, " ").trim().slice(0, 600);
  return {
    rec: {
      direction,
      orderType,
      entry,
      limitPrice,
      sl,
      tp,
      confidence: null,
      reason: direction === "WAIT" ? reason : "",
      invalidation: "",
      invalidationConditions: [],
      cancelAfterSec: direction === "WAIT" ? null : parseManualCancelAfterHint(raw),
    },
    error: null,
  };
}

function extractAiCancelAfterSec(
  obj: Record<string, unknown>,
  reason: string,
  invalidation: string,
  raw: string,
): number | null {
  const secKeys = [
    "cancel_after_sec", "cancel_after_seconds", "cancel_in_sec", "cancel_in_seconds",
    "ttl_sec", "ttl_seconds", "limit_ttl_sec", "limit_ttl_seconds",
  ];
  for (const k of secKeys) {
    if (!(k in obj)) continue;
    const n = toAiNumber(obj[k]);
    if (n == null) continue;
    const v = clampManualCancelAfterSec(n);
    if (v != null) return v;
  }
  const minKeys = [
    "cancel_after_min", "cancel_after_mins", "cancel_after_minutes",
    "cancel_in_min", "cancel_in_mins", "cancel_in_minutes",
    "ttl_min", "ttl_mins", "ttl_minutes", "limit_ttl_min", "limit_ttl_minutes",
  ];
  for (const k of minKeys) {
    if (!(k in obj)) continue;
    const n = toAiNumber(obj[k]);
    if (n == null) continue;
    const v = clampManualCancelAfterSec(n * 60);
    if (v != null) return v;
  }
  const textKeys = [
    "cancel_after", "cancel_after_text", "cancel_time", "cancel_in",
    "limit_cancel_after", "limit_ttl", "ttl",
  ];
  for (const k of textKeys) {
    const val = obj[k];
    if (typeof val !== "string") continue;
    const v = parseManualCancelAfterText(val);
    if (v != null) return v;
  }
  // Свободные условия отмены/обоснование разбираем только рядом со словами
  // про отмену/ожидание/срок: иначе «закрытие 15m ниже 30.60» или «на 5m
  // графике» превращались бы в TTL 15/5 минут.
  const conditionKeys = ["cancel_condition", "invalidation_condition", "cancel_if"];
  for (const k of conditionKeys) {
    const val = obj[k];
    if (typeof val !== "string") continue;
    const v = parseManualCancelAfterHint(val);
    if (v != null) return v;
  }
  // Если Claude не заполнил отдельное поле, ищем время в тексте обоснования
  // или условия отмены (например, «если за 1-2 часа не исполнится»).
  for (const text of [invalidation, reason]) {
    if (!text) continue;
    const v = parseManualCancelAfterHint(text);
    if (v != null) return v;
  }
  return parseManualCancelAfterHint(raw);
}

function parseAiRecommendation(raw: string): { rec: AiRecommendation | null; error: string | null } {
  const block = extractJsonBlock(raw);
  if (!block) return parseAiPlainText(raw);
  let parsed: unknown;
  try {
    parsed = JSON.parse(block);
  } catch {
    try {
      const loose = block
        .replace(/[“”]/g, '"')
        .replace(/[‘’]/g, "'")
        .replace(/,\s*([}\]])/g, "$1");
      parsed = JSON.parse(loose);
    } catch {
      const fallback = parseAiPlainText(raw);
      if (fallback.rec) return fallback;
      return {
        rec: null,
        error:
          "Не удалось разобрать JSON из ответа. Попросите Claude вернуть строго валидный JSON " +
          "по схеме из промпта (без markdown и пояснений).",
      };
    }
  }
  if (!parsed || typeof parsed !== "object") {
    return parseAiPlainText(raw);
  }
  const rawObj = parsed as Record<string, unknown>;
  let obj: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rawObj)) {
    obj[k.trim().toLowerCase().replace(/[\s-]+/g, "_")] = v;
  }
  const nested = obj.recommendation ?? obj.result ?? obj.signal_data;
  if (nested && typeof nested === "object" && !Array.isArray(nested)) {
    const merged: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(nested as Record<string, unknown>)) {
      merged[k.trim().toLowerCase().replace(/[\s-]+/g, "_")] = v;
    }
    obj = { ...obj, ...merged };
  }
  const direction = normalizeAiDirection(obj.direction ?? obj.side ?? obj.signal ?? obj.bias);
  if (!direction) {
    const rawDir = String(obj.direction ?? obj.side ?? obj.signal ?? obj.bias ?? "").trim();
    return { rec: null, error: `Не распознано направление: "${rawDir || "пусто"}". Ожидается LONG, SHORT или WAIT.` };
  }
  const entry = (() => {
    const n = toAiNumber(obj.entry ?? obj.entry_price ?? obj.entryprice ?? obj.price);
    return n != null && n > 0 ? n : null;
  })();
  const orderType = direction === "WAIT"
    ? null
    : normalizeAiOrderType(obj.order_type ?? obj.ordertype ?? obj.order ?? obj.type ?? obj.entry_type ?? obj.execution_type);
  const limitPrice = (() => {
    const n = toAiNumber(obj.limit_price ?? obj.limitprice ?? obj.entry_limit ?? obj.limit);
    return n != null && n > 0 ? n : null;
  })();
  const sl = toAiNumber(obj.sl ?? obj.stop_loss ?? obj.stoploss ?? obj.sl_price ?? obj.slprice ?? obj.stop);
  const tp = toAiNumber(
    obj.tp ?? obj.take_profit ?? obj.takeprofit ?? obj.tp_price ?? obj.tpprice ?? obj.tp1 ?? obj.target,
  );
  let confidence = toAiNumber(obj.confidence ?? obj.conf);
  if (confidence != null && confidence > 1 && confidence <= 100) confidence /= 100;
  const reasonRaw = obj.reason ?? obj.reasons ?? obj.rationale ?? obj.comment ?? "";
  const reason = Array.isArray(reasonRaw) ? reasonRaw.map(String).join("; ") : String(reasonRaw ?? "");
  const invalidationRaw = obj.invalidation ?? obj.invalidation_condition ?? obj.cancel_if ?? "";
  const invalidation = Array.isArray(invalidationRaw) ? invalidationRaw.map(String).join("; ") : String(invalidationRaw ?? "");
  const invalidationConditionsRaw =
    obj.invalidation_conditions ?? obj.invalidationconditions ?? obj.cancel_conditions ?? obj.invalidation_rules;
  let invalidationConditions = normalizeManualInvalidationConditions(invalidationConditionsRaw);
  if (invalidationConditions.length === 0 && invalidation.trim()) {
    // Запасной разбор, если Claude ответил по старой схеме без
    // invalidation_conditions, но написал условие текстом.
    invalidationConditions = parseManualInvalidationText(invalidation);
  }
  const cancelAfterSec = direction === "WAIT"
    ? null
    : extractAiCancelAfterSec(obj, reason, invalidation, raw);
  if (direction !== "WAIT") {
    if (sl == null || sl <= 0 || tp == null || tp <= 0) {
      return { rec: null, error: "Для LONG/SHORT нужны положительные абсолютные цены sl и tp." };
    }
    if (orderType === "limit" && (limitPrice ?? entry) == null) {
      return {
        rec: null,
        error: "Claude выбрал лимитный ордер, но не указал цену лимита/entry. Попросите указать конкретную цену входа.",
      };
    }
  }
  return {
    rec: {
      direction,
      orderType,
      entry,
      limitPrice,
      sl: sl != null && sl > 0 ? sl : null,
      tp: tp != null && tp > 0 ? tp : null,
      confidence: confidence != null && Number.isFinite(confidence) ? confidence : null,
      reason,
      invalidation,
      invalidationConditions,
      cancelAfterSec,
    },
    error: null,
  };
}

interface SavedManualUi {
  symbol: string;
  timeframe: MarketTimeframe;
  side: ManualOrderSide;
  orderType: ManualOrderType;
  limitPrice: string;
  volume: string;
  slPct: string;
  tpPct: string;
  aiPanelOpen: boolean;
  aiPrompt: string;
  aiAnswer: string;
  aiApplied: string | null;
  aiRec: AiRecommendation | null;
  limitTtlSec: number | null;
  invalidationText: string;
  invalidationConditions: ManualInvalidationCondition[];
}

function storageGet(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key: string, value: string): boolean {
  try {
    window.localStorage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}

function storageRemove(key: string) {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // ignore
  }
}

function savedNum(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && v > 0 ? v : null;
}

function loadManualUi(symbol: string): SavedManualUi | null {
  try {
    const raw = storageGet(MANUAL_UI_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<SavedManualUi> | null;
    if (!parsed || parsed.symbol !== symbol) return null;
    const timeframe = TIMEFRAMES.includes(parsed.timeframe as MarketTimeframe)
      ? parsed.timeframe as MarketTimeframe
      : null;
    if (!timeframe) return null;
    const side: ManualOrderSide = parsed.side === "SHORT" ? "SHORT" : "LONG";
    const orderType: ManualOrderType = parsed.orderType === "limit" ? "limit" : "market";
    let aiRec: AiRecommendation | null = null;
    if (parsed.aiRec && typeof parsed.aiRec === "object") {
      const r = parsed.aiRec as Partial<AiRecommendation>;
      const direction = r.direction === "LONG" || r.direction === "SHORT" || r.direction === "WAIT"
        ? r.direction
        : null;
      if (direction) {
        aiRec = {
          direction,
          orderType: r.orderType === "limit" || r.orderType === "market" ? r.orderType : null,
          entry: savedNum(r.entry),
          limitPrice: savedNum(r.limitPrice),
          sl: savedNum(r.sl),
          tp: savedNum(r.tp),
          confidence: typeof r.confidence === "number" && Number.isFinite(r.confidence) ? r.confidence : null,
          reason: typeof r.reason === "string" ? r.reason : "",
          invalidation: typeof r.invalidation === "string" ? r.invalidation : "",
          invalidationConditions: normalizeManualInvalidationConditions(r.invalidationConditions),
          cancelAfterSec: savedNum(r.cancelAfterSec),
        };
      }
    }
    return {
      symbol,
      timeframe,
      side,
      orderType,
      limitPrice: typeof parsed.limitPrice === "string" ? parsed.limitPrice : "",
      volume: typeof parsed.volume === "string" ? parsed.volume : String(DEFAULT_VOLUME_USD),
      slPct: typeof parsed.slPct === "string" ? parsed.slPct : String(DEFAULT_SL_PCT),
      tpPct: typeof parsed.tpPct === "string" ? parsed.tpPct : String(DEFAULT_TP_PCT),
      aiPanelOpen: Boolean(parsed.aiPanelOpen),
      aiPrompt: typeof parsed.aiPrompt === "string" ? parsed.aiPrompt : "",
      aiAnswer: typeof parsed.aiAnswer === "string" ? parsed.aiAnswer : "",
      aiApplied: typeof parsed.aiApplied === "string" ? parsed.aiApplied : null,
      aiRec,
      limitTtlSec: savedNum(parsed.limitTtlSec),
      invalidationText:
        typeof parsed.invalidationText === "string"
          ? parsed.invalidationText
          : (aiRec?.invalidation ?? ""),
      invalidationConditions: normalizeManualInvalidationConditions(
        parsed.invalidationConditions ?? aiRec?.invalidationConditions ?? [],
      ),
    };
  } catch {
    return null;
  }
}

function loadManualImage(symbol: string, timeframe: MarketTimeframe): string | null {
  try {
    const raw = storageGet(MANUAL_IMAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { symbol?: unknown; timeframe?: unknown; dataUrl?: unknown };
    if (parsed.symbol !== symbol || parsed.timeframe !== timeframe) return null;
    if (typeof parsed.dataUrl !== "string" || !parsed.dataUrl.startsWith("data:image/png;base64,")) return null;
    return parsed.dataUrl;
  } catch {
    return null;
  }
}

function saveManualImage(symbol: string, timeframe: MarketTimeframe, dataUrl: string) {
  storageSet(MANUAL_IMAGE_KEY, JSON.stringify({ symbol, timeframe, dataUrl }));
}

function loadManualScroll(symbol: string): number | null {
  try {
    const raw = storageGet(MANUAL_SCROLL_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { symbol?: unknown; top?: unknown };
    if (parsed.symbol !== symbol) return null;
    return typeof parsed.top === "number" && Number.isFinite(parsed.top) && parsed.top >= 0
      ? parsed.top
      : null;
  } catch {
    return null;
  }
}

function saveManualScroll(symbol: string, top: number) {
  storageSet(MANUAL_SCROLL_KEY, JSON.stringify({ symbol, top: Math.max(0, Math.round(top)) }));
}

function clearManualUiStorage() {
  storageRemove(MANUAL_UI_KEY);
  storageRemove(MANUAL_IMAGE_KEY);
  storageRemove(MANUAL_SCROLL_KEY);
}

function blobToDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(new Error("Не удалось сохранить скриншот"));
    reader.readAsDataURL(blob);
  });
}

async function exportChartSvgToPng(
  svg: SVGSVGElement,
  meta: { title: string; subtitle: string },
): Promise<Blob> {
  const clone = svg.cloneNode(true) as SVGSVGElement;
  clone.querySelectorAll("[data-ai-hide]").forEach((el) => el.remove());
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  clone.setAttribute("width", String(VIEW_W));
  clone.setAttribute("height", String(VIEW_H));
  const ns = "http://www.w3.org/2000/svg";
  const bg = document.createElementNS(ns, "rect");
  bg.setAttribute("x", "0");
  bg.setAttribute("y", "0");
  bg.setAttribute("width", String(VIEW_W));
  bg.setAttribute("height", String(VIEW_H));
  bg.setAttribute("fill", "#09090b");
  clone.insertBefore(bg, clone.firstChild);

  const svgText = new XMLSerializer().serializeToString(clone);
  const svgUrl = URL.createObjectURL(new Blob([svgText], { type: "image/svg+xml;charset=utf-8" }));
  try {
    const img = new Image();
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve();
      img.onerror = () => reject(new Error("Не удалось отрисовать SVG графика"));
      img.src = svgUrl;
    });
    const scale = 2;
    const headerH = 44;
    const canvas = document.createElement("canvas");
    canvas.width = VIEW_W * scale;
    canvas.height = (VIEW_H + headerH) * scale;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas недоступен в этом браузере");
    ctx.fillStyle = "#09090b";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.textBaseline = "middle";
    ctx.fillStyle = "#fafafa";
    ctx.font = "bold 15px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";
    ctx.textAlign = "left";
    ctx.fillText(meta.title, 16 * scale, (headerH * scale) / 2);
    ctx.fillStyle = "#a1a1aa";
    ctx.font = "12px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";
    ctx.textAlign = "right";
    ctx.fillText(meta.subtitle, canvas.width - 16 * scale, (headerH * scale) / 2);
    ctx.drawImage(img, 0, headerH * scale, VIEW_W * scale, VIEW_H * scale);
    return await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("Не удалось сохранить PNG"))), "image/png");
    });
  } finally {
    URL.revokeObjectURL(svgUrl);
  }
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallback ниже (HTTP/IP на телефоне часто без Clipboard API)
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

function canShareAiBlob(blob: Blob | null): boolean {
  if (!blob || typeof File === "undefined" || typeof navigator === "undefined" || typeof navigator.canShare !== "function") {
    return false;
  }
  try {
    return navigator.canShare({ files: [new File([blob], "chart.png", { type: "image/png" })] });
  } catch {
    return false;
  }
}

function CandleChart({
  candles,
  slPrice,
  tpPrice,
  currentPrice,
  limitPrice,
  cancelPrice,
  fullscreen,
  svgOutRef,
}: {
  candles: MarketCandle[];
  slPrice?: number | null;
  tpPrice?: number | null;
  currentPrice?: number | null;
  limitPrice?: number | null;
  cancelPrice?: number | null;
  fullscreen?: boolean;
  svgOutRef?: { current: SVGSVGElement | null };
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [hoverYPos, setHoverYPos] = useState<number | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);

  const visible = useMemo(() => candles.slice(-80), [candles]);
  const geom = useMemo(() => {
    if (visible.length === 0) return null;
    let lo = Infinity;
    let hi = -Infinity;
    let maxVol = 0;
    for (const c of visible) {
      lo = Math.min(lo, c.low);
      hi = Math.max(hi, c.high);
      if (c.bb_upper != null && Number.isFinite(c.bb_upper)) hi = Math.max(hi, c.bb_upper);
      if (c.bb_lower != null && Number.isFinite(c.bb_lower)) lo = Math.min(lo, c.bb_lower);
      if (c.volume > maxVol) maxVol = c.volume;
    }
    // SL/TP из диалога должны быть видны на графике (пунктирные линии).
    if (slPrice != null && Number.isFinite(slPrice)) {
      lo = Math.min(lo, slPrice);
      hi = Math.max(hi, slPrice);
    }
    if (tpPrice != null && Number.isFinite(tpPrice)) {
      lo = Math.min(lo, tpPrice);
      hi = Math.max(hi, tpPrice);
    }
    if (cancelPrice != null && Number.isFinite(cancelPrice)) {
      lo = Math.min(lo, cancelPrice);
      hi = Math.max(hi, cancelPrice);
    }
    if (currentPrice != null && Number.isFinite(currentPrice)) {
      lo = Math.min(lo, currentPrice);
      hi = Math.max(hi, currentPrice);
    }
    if (limitPrice != null && Number.isFinite(limitPrice)) {
      lo = Math.min(lo, limitPrice);
      hi = Math.max(hi, limitPrice);
    }
    if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi <= lo) {
      lo = Math.min(...visible.map((c) => c.low));
      hi = Math.max(...visible.map((c) => c.high));
    }
    const span = hi - lo || Math.max(Math.abs(hi) * 0.01, 1e-9);
    const yMin = lo - span * 0.04;
    const yMax = hi + span * 0.04;
    const plotL = PAD_L;
    const plotR = VIEW_W - PAD_R;
    const plotW = plotR - plotL;
    const plotH = PRICE_BOTTOM - PRICE_TOP;
    const step = plotW / visible.length;
    const x = (i: number) => plotL + (i + 0.5) * step;
    const y = (price: number) => PRICE_TOP + ((yMax - price) / (yMax - yMin)) * plotH;
    const volMax = maxVol > 0 ? maxVol : 1;
    const vy = (vol: number) => VOL_BOTTOM - (vol / volMax) * (VOL_BOTTOM - VOL_TOP);
    return { plotL, plotR, plotW, yMin, yMax, step, x, y, vy };
  }, [visible, slPrice, tpPrice, currentPrice, limitPrice, cancelPrice]);

  const clearHover = () => {
    setHoverIdx(null);
    setHoverYPos(null);
  };

  const updateHover = (clientX: number, clientY: number) => {
    if (!geom || !svgRef.current) return;
    const svg = svgRef.current;
    let px = 0;
    let py = 0;
    let mapped = false;
    // getScreenCTM учитывает viewBox, растяжение fullscreen и CSS-поворот
    // оверлея на телефоне — координаты касания/мышки попадают точно.
    try {
      const ctm = svg.getScreenCTM();
      if (ctm) {
        const pt = svg.createSVGPoint();
        pt.x = clientX;
        pt.y = clientY;
        const local = pt.matrixTransform(ctm.inverse());
        px = local.x;
        py = local.y;
        mapped = true;
      }
    } catch {
      // fallback ниже
    }
    if (!mapped) {
      const rect = svg.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      px = ((clientX - rect.left) / rect.width) * VIEW_W;
      py = ((clientY - rect.top) / rect.height) * VIEW_H;
    }

    // Вертикальная линия — по ближайшей свече под курсором.
    const rel = (px - PAD_L) / geom.step;
    if (rel < 0 || rel >= visible.length) {
      setHoverIdx(null);
    } else {
      setHoverIdx(Math.max(0, Math.min(visible.length - 1, Math.floor(rel))));
    }

    // Горизонтальная линия — ровно на высоте курсора; цена считается из этой
    // высоты при отрисовке, поэтому всегда соответствует мышке/пальцу.
    if (py < PRICE_TOP || py > PRICE_BOTTOM) {
      setHoverYPos(null);
    } else {
      setHoverYPos(py);
    }
  };

  if (!geom || visible.length === 0) {
    return (
      <div className={fullscreen ? "flex min-h-0 flex-1 items-center justify-center rounded-lg border border-zinc-800 bg-zinc-950 text-sm text-zinc-500" : "flex h-[300px] items-center justify-center rounded-lg border border-zinc-800 bg-zinc-950 text-sm text-zinc-500"}>
        Нет свечей для отображения
      </div>
    );
  }

  // Больше отметок цены на оси (9 значений вместо 5), чтобы уровни читались точнее.
  const gridPrices = Array.from({ length: 9 }, (_, i) => geom.yMin + ((geom.yMax - geom.yMin) * i) / 8);
  const bbUpper = visible
    .map((c, i) => (c.bb_upper != null ? `${geom.x(i)},${geom.y(c.bb_upper)}` : null))
    .filter(Boolean)
    .join(" ");
  const bbLower = visible
    .map((c, i) => (c.bb_lower != null ? `${geom.x(i)},${geom.y(c.bb_lower)}` : null))
    .filter(Boolean)
    .join(" ");
  const bbMiddle = visible
    .map((c, i) => (c.bb_middle != null ? `${geom.x(i)},${geom.y(c.bb_middle)}` : null))
    .filter(Boolean)
    .join(" ");
  const ema20 = visible
    .map((c, i) => (c.ema20 != null ? `${geom.x(i)},${geom.y(c.ema20)}` : null))
    .filter(Boolean)
    .join(" ");
  const ema50 = visible
    .map((c, i) => (c.ema50 != null ? `${geom.x(i)},${geom.y(c.ema50)}` : null))
    .filter(Boolean)
    .join(" ");
  const bodyW = Math.max(2, geom.step * 0.62);
  const active = hoverIdx != null ? visible[hoverIdx] : visible[visible.length - 1];
  const hoverY = hoverYPos;
  const hoverPrice = hoverYPos != null
    ? geom.yMax - ((hoverYPos - PRICE_TOP) / (PRICE_BOTTOM - PRICE_TOP)) * (geom.yMax - geom.yMin)
    : null;
  const hoverTagW = 78;
  const hoverTagH = 18;
  const hoverTagY = hoverY != null
    ? Math.max(PRICE_TOP, Math.min(hoverY - hoverTagH / 2, PRICE_BOTTOM - hoverTagH))
    : null;
  const currentY = currentPrice != null && Number.isFinite(currentPrice) ? geom.y(currentPrice) : null;
  const currentTagW = 84;
  const currentTagH = 18;
  const currentTagY = currentY != null
    ? Math.max(PRICE_TOP, Math.min(currentY - currentTagH / 2, PRICE_BOTTOM - currentTagH))
    : null;
  const limitY = limitPrice != null && Number.isFinite(limitPrice) ? geom.y(limitPrice) : null;
  const limitTagW = 102;
  const limitTagH = 16;
  const limitTagY = limitY != null
    ? Math.max(PRICE_TOP, Math.min(limitY - limitTagH / 2, PRICE_BOTTOM - limitTagH))
    : null;

  return (
    <div className={fullscreen ? "flex min-h-0 flex-1 flex-col" : undefined}>
      <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-zinc-400">
        {currentPrice != null && (
          <span className="inline-flex items-center gap-1 rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[11px] font-bold text-zinc-900">
            Текущая цена: ${fmtPrice(currentPrice)}
          </span>
        )}
        <span className="inline-flex items-center gap-1"><span className="inline-block h-0.5 w-4 bg-sky-400" />EMA20</span>
        <span className="inline-flex items-center gap-1"><span className="inline-block h-0.5 w-4 bg-fuchsia-400" />EMA50</span>
        <span className="inline-flex items-center gap-1"><span className="inline-block h-0.5 w-4 bg-amber-400" />BB(20,2)</span>
        <span className="inline-flex items-center gap-1"><span className="inline-block h-0.5 w-4 bg-zinc-400" />BB middle</span>
        {cancelPrice != null && (
          <span className="inline-flex items-center gap-1"><span className="inline-block h-0.5 w-4 bg-orange-400" />Отмена (цена отмены)</span>
        )}
        <span className="ml-auto font-mono text-zinc-300">
          {active ? (
            <>
              O {fmtPrice(active.open)} · H {fmtPrice(active.high)} · L {fmtPrice(active.low)} · C {fmtPrice(active.close)} · V {Math.round(active.volume).toLocaleString("ru-RU")}
              {active.bb_upper != null && active.bb_lower != null
                ? ` · BB ${fmtPrice(active.bb_lower)}…${fmtPrice(active.bb_upper)}`
                : ""}
            </>
          ) : "—"}
        </span>
      </div>
      <div className={fullscreen ? "min-h-0 flex-1 overflow-hidden rounded-lg border border-zinc-800 bg-zinc-950" : "overflow-hidden rounded-lg border border-zinc-800 bg-zinc-950"}>
        <svg
          ref={(el) => {
            svgRef.current = el;
            if (svgOutRef) svgOutRef.current = el;
          }}
          viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
          preserveAspectRatio={fullscreen ? "none" : "xMidYMid meet"}
          className={fullscreen ? "h-full w-full touch-none select-none" : "h-auto w-full touch-none select-none"}
          onPointerMove={(e) => updateHover(e.clientX, e.clientY)}
          onPointerDown={(e) => {
            updateHover(e.clientX, e.clientY);
            if (e.pointerType !== "mouse") {
              try { e.currentTarget.setPointerCapture(e.pointerId); } catch { /* ignore */ }
            }
          }}
          onPointerUp={(e) => {
            if (e.pointerType !== "mouse") clearHover();
          }}
          onPointerCancel={clearHover}
          onPointerLeave={(e) => {
            if (e.pointerType === "mouse") clearHover();
          }}
        >
          {gridPrices.map((p) => (
            <g key={p}>
              <line
                x1={PAD_L}
                x2={VIEW_W - PAD_R}
                y1={geom.y(p)}
                y2={geom.y(p)}
                stroke="#27272a"
                strokeDasharray="3 4"
              />
              <text
                x={PAD_L - 6}
                y={geom.y(p) + 3}
                textAnchor="end"
                fontSize="10"
                fill="#71717a"
                fontFamily="monospace"
              >
                {fmtPrice(p)}
              </text>
            </g>
          ))}
          {slPrice != null && slPrice >= geom.yMin && slPrice <= geom.yMax && (
            <line
              data-ai-hide="preview-level"
              x1={geom.plotL}
              x2={geom.plotR}
              y1={geom.y(slPrice)}
              y2={geom.y(slPrice)}
              stroke="#f87171"
              strokeWidth={1}
              strokeDasharray="4 4"
            />
          )}
          {tpPrice != null && tpPrice >= geom.yMin && tpPrice <= geom.yMax && (
            <line
              data-ai-hide="preview-level"
              x1={geom.plotL}
              x2={geom.plotR}
              y1={geom.y(tpPrice)}
              y2={geom.y(tpPrice)}
              stroke="#34d399"
              strokeWidth={1}
              strokeDasharray="4 4"
            />
          )}
          {cancelPrice != null && cancelPrice >= geom.yMin && cancelPrice <= geom.yMax && (
            <line
              x1={geom.plotL}
              x2={geom.plotR}
              y1={geom.y(cancelPrice)}
              y2={geom.y(cancelPrice)}
              stroke="#fb923c"
              strokeWidth={1.5}
              strokeDasharray="2 3"
            />
          )}
          <line x1={PAD_L} x2={VIEW_W - PAD_R} y1={VOL_TOP} y2={VOL_TOP} stroke="#27272a" />
          <text x={PAD_L - 6} y={VOL_TOP + 10} textAnchor="end" fontSize="9" fill="#71717a">
            VOL
          </text>

          {visible.map((c, i) => {
            const cx = geom.x(i);
            const up = c.close >= c.open;
            const color = up ? "#34d399" : "#f87171";
            const top = geom.y(Math.max(c.open, c.close));
            const bottom = geom.y(Math.min(c.open, c.close));
            const bodyH = Math.max(1, bottom - top);
            const vTop = geom.vy(c.volume);
            return (
              <g key={c.time}>
                <line x1={cx} x2={cx} y1={geom.y(c.high)} y2={geom.y(c.low)} stroke={color} strokeWidth={1} />
                <rect
                  x={cx - bodyW / 2}
                  y={top}
                  width={bodyW}
                  height={bodyH}
                  fill={up ? "rgba(52,211,153,0.7)" : "rgba(248,113,113,0.7)"}
                  stroke={color}
                  strokeWidth={0.7}
                />
                <rect
                  x={cx - bodyW / 2}
                  y={vTop}
                  width={bodyW}
                  height={Math.max(1, VOL_BOTTOM - vTop)}
                  fill={up ? "rgba(52,211,153,0.35)" : "rgba(248,113,113,0.35)"}
                />
              </g>
            );
          })}

          {bbUpper && <polyline points={bbUpper} fill="none" stroke="#fbbf24" strokeWidth={1} opacity={0.85} />}
          {bbLower && <polyline points={bbLower} fill="none" stroke="#fbbf24" strokeWidth={1} opacity={0.85} />}
          {bbMiddle && (
            <polyline points={bbMiddle} fill="none" stroke="#a1a1aa" strokeWidth={1} strokeDasharray="4 3" opacity={0.8} />
          )}
          {ema20 && <polyline points={ema20} fill="none" stroke="#38bdf8" strokeWidth={1.2} opacity={0.9} />}
          {ema50 && <polyline points={ema50} fill="none" stroke="#e879f9" strokeWidth={1.1} opacity={0.8} />}

          {currentY != null && currentPrice != null && currentPrice >= geom.yMin && currentPrice <= geom.yMax && (
            <g>
              <line
                x1={geom.plotL}
                x2={geom.plotR}
                y1={currentY}
                y2={currentY}
                stroke="#fafafa"
                strokeWidth={1.2}
                opacity={0.9}
              />
              <rect
                x={geom.plotR - currentTagW - 2}
                y={currentTagY ?? currentY}
                width={currentTagW}
                height={currentTagH}
                rx={3}
                fill="#fafafa"
                stroke="#09090b"
                strokeWidth={0.8}
              />
              <text
                x={geom.plotR - currentTagW / 2 - 2}
                y={(currentTagY ?? currentY) + 12.5}
                textAnchor="middle"
                fontSize="10"
                fontWeight="700"
                fill="#09090b"
                fontFamily="monospace"
              >
                {fmtPrice(currentPrice)}
              </text>
            </g>
          )}

          {hoverIdx != null && (
            <line
              data-ai-hide="hover"
              x1={geom.x(hoverIdx)}
              x2={geom.x(hoverIdx)}
              y1={PRICE_TOP}
              y2={VOL_BOTTOM}
              stroke="#a1a1aa"
              strokeDasharray="3 3"
              strokeWidth={1}
            />
          )}
          {limitY != null && limitPrice != null && limitPrice >= geom.yMin && limitPrice <= geom.yMax && (
            <g data-ai-hide="preview-level">
              <line
                x1={geom.plotL}
                x2={geom.plotR}
                y1={limitY}
                y2={limitY}
                stroke="#fbbf24"
                strokeDasharray="5 3"
                strokeWidth={1.2}
              />
              <rect
                x={geom.plotL + 2}
                y={limitTagY ?? limitY}
                width={limitTagW}
                height={limitTagH}
                rx={3}
                fill="#fbbf24"
                stroke="#09090b"
                strokeWidth={0.8}
              />
              <text
                x={geom.plotL + 2 + limitTagW / 2}
                y={(limitTagY ?? limitY) + 11.5}
                textAnchor="middle"
                fontSize="9.5"
                fontWeight="700"
                fill="#09090b"
                fontFamily="monospace"
              >
                {`LIMIT ${fmtPrice(limitPrice)}`}
              </text>
            </g>
          )}

          {hoverY != null && hoverPrice != null && (
            <g data-ai-hide="hover">
              <line
                x1={geom.plotL}
                x2={geom.plotR}
                y1={hoverY}
                y2={hoverY}
                stroke="#e4e4e7"
                strokeDasharray="3 3"
                strokeWidth={1}
                opacity={0.85}
              />
              <rect
                x={geom.plotR - hoverTagW - 2}
                y={hoverTagY ?? hoverY}
                width={hoverTagW}
                height={hoverTagH}
                rx={3}
                fill="#18181b"
                stroke="#71717a"
                strokeWidth={0.8}
              />
              <text
                x={geom.plotR - hoverTagW / 2 - 2}
                y={(hoverTagY ?? hoverY) + 12.5}
                textAnchor="middle"
                fontSize="10"
                fill="#fafafa"
                fontFamily="monospace"
              >
                {fmtPrice(hoverPrice)}
              </text>
            </g>
          )}

          {[0, Math.floor(visible.length / 2), visible.length - 1].map((idx, pos) => {
            const c = visible[idx];
            if (!c) return null;
            const d = new Date(c.time);
            const label = `${String(d.getDate()).padStart(2, "0")}.${String(d.getMonth() + 1).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
            const anchor = pos === 0 ? "start" : pos === 2 ? "end" : "middle";
            return (
              <text
                key={`${idx}-${pos}`}
                x={geom.x(idx)}
                y={VIEW_H - 5}
                textAnchor={anchor}
                fontSize="10"
                fill="#71717a"
              >
                {label}
              </text>
            );
          })}
        </svg>
      </div>
    </div>
  );
}

// ── Dialog ──────────────────────────────────────────────────────────────────

interface Props {
  symbol: string;
  modeEnabled: boolean;
  onClose: () => void;
  onOpened?: () => void;
  initialOrder?: ManualOrder | null;
}

export default function ManualTradeDialog({ symbol, modeEnabled, onClose, onOpened, initialOrder }: Props) {
  const restoredUiRef = useRef<SavedManualUi | null | undefined>(undefined);
  if (restoredUiRef.current === undefined) restoredUiRef.current = loadManualUi(symbol);
  const restoredUi = restoredUiRef.current;
  // Если передан заказ (например, по клику в блоке «Ручные ордера»),
  // его параметры формируют начальное состояние формы.
  const ui: SavedManualUi | null = (() => {
    if (!initialOrder) return restoredUi;
    return {
      symbol,
      timeframe: restoredUi?.timeframe ?? "5m",
      side: initialOrder.side,
      orderType: initialOrder.order_type === "limit" ? "limit" : "market",
      limitPrice: initialOrder.order_type === "limit" && initialOrder.limit_price != null
        ? String(initialOrder.limit_price)
        : "",
      volume: String(initialOrder.volume_usd),
      slPct: String(Number(initialOrder.sl_pct.toFixed(4))),
      tpPct: String(Number(initialOrder.tp_pct.toFixed(4))),
      aiPanelOpen: restoredUi?.aiPanelOpen ?? false,
      aiPrompt: restoredUi?.aiPrompt ?? "",
      aiAnswer: restoredUi?.aiAnswer ?? "",
      aiApplied: restoredUi?.aiApplied ?? null,
      aiRec: restoredUi?.aiRec ?? null,
      limitTtlSec: null,
      invalidationText: "",
      invalidationConditions: [],
    };
  })();
  // Заказ, переданный из списка (например, по клику в блоке «Ручные ордера»).
  const prefillOrder = initialOrder ?? null;
  const dialogScrollRef = useRef<HTMLDivElement | null>(null);
  const scrollSaveTimerRef = useRef<number | null>(null);
  const latestScrollTopRef = useRef(0);
  const scrollRestorePendingRef = useRef<number | null>(loadManualScroll(symbol));
  const [timeframe, setTimeframe] = useState<MarketTimeframe>(ui?.timeframe ?? "5m");
  const [chartFullscreen, setChartFullscreen] = useState(false);
  const [data, setData] = useState<MarketCandlesResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const reqSeq = useRef(0);

  const [side, setSide] = useState<ManualOrderSide>(ui?.side ?? "LONG");
  const [orderType, setOrderType] = useState<ManualOrderType>(ui?.orderType ?? "market");
  const [limitPrice, setLimitPrice] = useState(ui?.limitPrice ?? "");
  const [volume, setVolume] = useState(ui?.volume ?? String(DEFAULT_VOLUME_USD));
  const [slPct, setSlPct] = useState(ui?.slPct ?? String(DEFAULT_SL_PCT));
  const [tpPct, setTpPct] = useState(ui?.tpPct ?? String(DEFAULT_TP_PCT));
  // Индивидуальный TTL отмены лимита из рекомендации Claude (секунды);
  // null — использовать глобальный TTL из настроек.
  const [limitTtlSec, setLimitTtlSec] = useState<number | null>(ui?.limitTtlSec ?? null);
  // Условия дополнительной отмены лимита до исполнения (из ответа Claude).
  const [invalidationText, setInvalidationText] = useState<string>(ui?.invalidationText ?? "");
  const [invalidationConditions, setInvalidationConditions] = useState<ManualInvalidationCondition[]>(
    ui?.invalidationConditions ?? [],
  );
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [order, setOrder] = useState<ManualOrder | null>(null);
  const [orderSubmitted, setOrderSubmitted] = useState(false);
  // Показываемый заказ: созданный в этом диалоге важнее предзаполненного из
  // списка — иначе после отправки нового ордера видны старые deadline/время.
  // После отправки новый ордер «перекрывает» предзаполненный: когда он
  // завершится и сбросится из формы, не возвращаемся к старому TTL.
  const sourceOrder = order ?? (orderSubmitted ? null : prefillOrder);
  const placedAt = sourceOrder != null ? (sourceOrder.claimed_at ?? sourceOrder.created_at) : null;
  const sourceStatus = sourceOrder?.status ?? null;
  const sourceFinished = sourceStatus === "done" || sourceStatus === "cancelled" || sourceStatus === "failed";
  const sourceStatusLabel = sourceStatus === "pending" ? "Ожидание"
    : sourceStatus === "claimed" ? "Выполняется"
    : sourceStatus === "done" ? "Готово"
    : sourceStatus === "failed" ? "Не выполнен"
    : sourceStatus === "cancelled" ? "Отменён"
    : null;
  const [activeTrade, setActiveTrade] = useState<OpenTradeRow | null>(null);
  const [botPosition, setBotPosition] = useState<BotPositionRow | null>(null);
  const [livePrice, setLivePrice] = useState<number | null>(null);
  const [aiPanelOpen, setAiPanelOpen] = useState(ui?.aiPanelOpen ?? false);
  const [aiBusy, setAiBusy] = useState(false);
  const [aiBlob, setAiBlob] = useState<Blob | null>(null);
  const [aiPrompt, setAiPrompt] = useState(ui?.aiPrompt ?? "");
  const [aiAnswer, setAiAnswer] = useState(ui?.aiAnswer ?? "");
  const [aiError, setAiError] = useState<string | null>(null);
  const [aiParseError, setAiParseError] = useState<string | null>(null);
  const [aiCopied, setAiCopied] = useState<"image" | "prompt" | null>(null);
  const [aiRec, setAiRec] = useState<AiRecommendation | null>(ui?.aiRec ?? null);
  const [aiApplied, setAiApplied] = useState<string | null>(ui?.aiApplied ?? null);
  const [aiApi, setAiApi] = useState<ManualAiApiSettings>(() => loadManualAiApiSettings());
  const [aiApiBusy, setAiApiBusy] = useState(false);
  const [aiApiError, setAiApiError] = useState<string | null>(null);
  const [aiApiMeta, setAiApiMeta] = useState<string | null>(null);
  const aiChartRef = useRef<SVGSVGElement | null>(null);
  const legSigRef = useRef<string | null | undefined>(undefined);
  const timeframeRef = useRef(timeframe);
  timeframeRef.current = timeframe;
  const onOpenedRef = useRef(onOpened);
  onOpenedRef.current = onOpened;

  // Сохраняем настройки бесплатного API-разбора отдельно от формы, чтобы они
  // не раздували снимок диалога и не смешивались с данными заявки.
  useEffect(() => {
    storageSet(MANUAL_AI_API_KEY, JSON.stringify(aiApi));
  }, [aiApi]);

  // Восстанавливаем сохранённый скриншот AI-панели после перезагрузки вкладки.
  useEffect(() => {
    const dataUrl = loadManualImage(symbol, ui?.timeframe ?? "5m");
    if (!dataUrl) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await fetch(dataUrl);
        const blob = await resp.blob();
        if (!cancelled) setAiBlob(blob);
      } catch {
        // Битый/недоступный кэш изображения игнорируем — график можно пересоздать кнопкой.
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [symbol]);

  // Сохраняем параметры формы и AI-панели, чтобы возврат из другого приложения
  // после перезагрузки страницы не терял введённые данные.
  useEffect(() => {
    const snapshot: SavedManualUi = {
      symbol,
      timeframe,
      side,
      orderType,
      limitPrice,
      volume,
      slPct,
      tpPct,
      aiPanelOpen,
      aiPrompt,
      aiAnswer,
      aiApplied,
      aiRec,
      limitTtlSec,
      invalidationText,
      invalidationConditions,
    };
    storageSet(MANUAL_UI_KEY, JSON.stringify(snapshot));
  }, [symbol, timeframe, side, orderType, limitPrice, volume, slPct, tpPct, aiPanelOpen, aiPrompt, aiAnswer, aiApplied, aiRec, limitTtlSec, invalidationText, invalidationConditions]);

  // Восстанавливаем позицию прокрутки диалога после перезагрузки.
  useEffect(() => {
    if (scrollRestorePendingRef.current == null) return;
    const restore = () => {
      const top = scrollRestorePendingRef.current;
      if (top == null) return;
      if (dialogScrollRef.current) dialogScrollRef.current.scrollTop = top;
    };
    const t1 = window.setTimeout(restore, 100);
    const t2 = window.setTimeout(() => {
      restore();
      scrollRestorePendingRef.current = null;
    }, 600);
    return () => {
      window.clearTimeout(t1);
      window.clearTimeout(t2);
    };
  }, []);

  useEffect(() => {
    if (!aiBlob || scrollRestorePendingRef.current == null) return;
    const t = window.setTimeout(() => {
      const top = scrollRestorePendingRef.current;
      if (top != null && dialogScrollRef.current) dialogScrollRef.current.scrollTop = top;
    }, 80);
    return () => window.clearTimeout(t);
  }, [aiBlob]);

  useEffect(() => () => {
    if (scrollSaveTimerRef.current != null) window.clearTimeout(scrollSaveTimerRef.current);
  }, []);

  const closeDialog = () => {
    if (scrollSaveTimerRef.current != null) {
      window.clearTimeout(scrollSaveTimerRef.current);
      scrollSaveTimerRef.current = null;
    }
    clearManualUiStorage();
    onClose();
  };

  const loadCandles = async (tf: MarketTimeframe) => {
    const seq = ++reqSeq.current;
    setLoading(true);
    setLoadError(null);
    try {
      const resp = await fetchMarketCandles(symbol, tf);
      if (seq !== reqSeq.current) return;
      setData(resp);
    } catch (e) {
      if (seq !== reqSeq.current) return;
      setLoadError(friendlyError(e));
    } finally {
      if (seq === reqSeq.current) setLoading(false);
    }
  };

  const loadCandlesRef = useRef(loadCandles);
  loadCandlesRef.current = loadCandles;

  useEffect(() => {
    void loadCandles(timeframe);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [symbol, timeframe]);

  // Активная нога по строке trades. PositionTracker.update_open_trade патчит
  // ту же строку при каждом reverse (direction/entry/SL/TP/qty), поэтому
  // опрос /trades даёт новую ногу быстрее, чем heartbeat позиции бота.
  useEffect(() => {
    let cancelled = false;
    let inFlight = false;
    legSigRef.current = undefined;
    setActiveTrade(null);
    setBotPosition(null);

    const poll = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const [tradesRes, botRes] = await Promise.allSettled([
          fetchTrades(symbol, 20),
          fetchBot(symbol),
        ]);
        if (cancelled) return;
        if (botRes.status === "fulfilled") {
          const nextPos = parseBotPosition(botRes.value?.position);
          setBotPosition((prev) => {
            if (!prev && !nextPos) return prev;
            if (!prev || !nextPos) return nextPos;
            const same =
              prev.direction === nextPos.direction &&
              prev.entry_price === nextPos.entry_price &&
              prev.sl_price === nextPos.sl_price &&
              prev.tp1_price === nextPos.tp1_price &&
              prev.tp2_price === nextPos.tp2_price &&
              prev.remaining_qty === nextPos.remaining_qty &&
              Boolean(prev.tp1_hit) === Boolean(nextPos.tp1_hit);
            return same ? prev : nextPos;
          });
        }
        if (tradesRes.status === "fulfilled") {
          const resp = tradesRes.value as { trades?: OpenTradeRow[] } | null;
          const rows = Array.isArray(resp?.trades) ? resp.trades : [];
          const openTrades = rows
            .filter(isOpenTrade)
            .sort((a, b) => {
              const ta = String(a.entry_time ?? "");
              const tb = String(b.entry_time ?? "");
              if (ta !== tb) return tb.localeCompare(ta);
              return Number(b.id) - Number(a.id);
            });
          const openTrade = openTrades[0] ?? null;
          const sig = tradeLegSignature(openTrade);
          const prevSig = legSigRef.current;
          legSigRef.current = sig;
          setActiveTrade((prev) => (tradeLegSignature(prev) === sig ? prev : openTrade));
          // Появилась новая нога (или сменились её уровни) — заново грузим свечи
          // и перерисовываем график под текущую ногу. Первый ответ опроса не
          // считаем сменой ноги: начальная загрузка свечей уже идёт.
          if (prevSig !== undefined && sig !== prevSig) {
            void loadCandlesRef.current(timeframeRef.current);
          }
        }
      } catch {
        // Временный сбой опроса не должен ломать диалог.
      } finally {
        inFlight = false;
      }
    };

    void poll();
    const id = window.setInterval(() => { void poll(); }, 1000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [symbol]);

  // Текущая mark-цена (обновляется чаще, чем свечи).
  useEffect(() => {
    let cancelled = false;
    let inFlight = false;
    setLivePrice(null);
    const pollPrice = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const resp = await fetchTickerPrice(symbol);
        if (cancelled) return;
        const p = positivePrice(resp?.price);
        if (p != null) setLivePrice((prev) => (prev === p ? prev : p));
      } catch {
        // Нет живого тикера — останется lastClose свечей.
      } finally {
        inFlight = false;
      }
    };
    void pollPrice();
    const id = window.setInterval(() => { void pollPrice(); }, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [symbol]);

  // Показываем только данные текущего таймфрейма (кэш последнего ответа).
  const candles = data?.timeframe === timeframe ? data.candles : [];
  const indicators = data?.timeframe === timeframe ? data.indicators : null;
  const lastClose = indicators?.last_close ?? candles[candles.length - 1]?.close ?? null;
  const currentPrice = livePrice ?? lastClose;
  const trendInfo = trendStrengthInfo(indicators?.adx ?? null);

  const volumeNum = parsePositive(volume);
  const slNum = parsePositive(slPct);
  const tpNum = parsePositive(tpPct);
  const limitNum = orderType === "limit" ? parsePositive(limitPrice) : null;
  const limitValid = orderType !== "limit" || limitNum != null;
  const priceBasis = orderType === "limit" ? limitNum : currentPrice;
  const limitCrossing = orderType === "limit" && limitNum != null && currentPrice != null
    && (side === "LONG" ? limitNum >= currentPrice : limitNum <= currentPrice);
  const lossUsd = volumeNum != null && slNum != null ? (volumeNum * slNum) / 100 : null;
  const profitUsd = volumeNum != null && tpNum != null ? (volumeNum * tpNum) / 100 : null;
  // Предпросмотр уровней по форме (для полей ввода и когда позиции нет).
  // Для лимита считаем от цены лимита — после исполнения бот пересчитает от fill.
  const slPrice = priceBasis != null && slNum != null
    ? side === "LONG" ? priceBasis * (1 - slNum / 100) : priceBasis * (1 + slNum / 100)
    : null;
  const tpPrice = priceBasis != null && tpNum != null
    ? side === "LONG" ? priceBasis * (1 + tpNum / 100) : priceBasis * (1 - tpNum / 100)
    : null;
  // Граница отмены лимитного ордера — та же, что в bot/_limit_cancel_check:
  // LONG: цена должна оставаться выше SL-границы (отмена при цене <= SL);
  // SHORT: цена должна оставаться ниже TP-границы (отмена при цене >= TP).
  const cancelPrice = orderType === "limit" && limitValid
    ? (side === "LONG" ? slPrice : tpPrice)
    : null;
  // Время отмены по TTL: для созданного/предзаполненного лимитного заказа
  // бот/api сообщает deadline (cancel_at / limit_cancel_at), берём самое
  // раннее из них.
  const cancelDeadline = useMemo(
    () => manualOrderCancelDeadline(sourceOrder),
    [sourceOrder],
  );
  // Условия отмены: для созданного/предзаполненного ордера показываем
  // сохранённые в нём (и проверяемые ботом), для новой формы — из Claude.
  const orderInvalidationConditions = sourceOrder
    ? normalizeManualInvalidationConditions(sourceOrder.invalidation_conditions)
    : (orderType === "limit" ? invalidationConditions : []);
  const orderInvalidationText = sourceOrder
    ? (sourceOrder.invalidation ?? "")
    : (orderType === "limit" ? invalidationText : "");
  // Не useMemo: проверка «срок истёк» должна пересчитываться на каждом рендере.
  const cancelInfoText = (() => {
    if (cancelPrice == null) return null;
    const cond = side === "LONG" ? "≤" : "≥";
    let text = `Отмена при цене ${cond} $${fmtPrice(cancelPrice)}`;
    // Текущая цена уже достигла границы? (LONG: цена <= граница; SHORT: >=).
    // Для завершённого ордера не пишем «отмена сработает» — это вводит в заблуждение.
    if (currentPrice != null && !sourceFinished) {
      const crossed = side === "LONG" ? currentPrice <= cancelPrice : currentPrice >= cancelPrice;
      if (crossed) text += " — цена уже на границе, отмена сработает";
    }
    if (cancelDeadline != null) {
      text += sourceFinished
        ? ` — TTL-срок: ${fmtKyivShort(cancelDeadline)}`
        : ` — отмена по времени: ${fmtKyivShort(cancelDeadline)}`;
      if (Date.parse(cancelDeadline) <= Date.now()) text += " (срок истёк)";
    }
    return text;
  })();

  // Для графика при открытой позиции берём реальные уровни активной ноги из
  // trades: после reverse они меняются, и пунктирные линии должны сдвигаться
  // вместе с направлением/входом новой ноги. SL всегда красный, TP зелёный:
  // у LONG SL ниже/TP выше, у SHORT SL выше (красная верхняя) / TP ниже
  // (зелёная нижняя).
  const posMatches = activeTrade != null && positionMatchesTrade(botPosition, activeTrade);
  const activeSlPrice = activeTrade
    ? (posMatches ? positivePrice(botPosition?.sl_price) : null) ?? positivePrice(activeTrade.sl_price)
    : null;
  const activeTpPrice = activeTrade
    ? (posMatches
        ? botPosition?.tp1_hit
          ? positivePrice(botPosition?.tp2_price) ?? positivePrice(botPosition?.tp1_price)
          : positivePrice(botPosition?.tp1_price) ?? positivePrice(botPosition?.tp2_price)
        : null) ?? positivePrice(activeTrade.tp1_price) ?? positivePrice(activeTrade.tp2_price)
    : null;
  const chartSlPrice = activeTrade ? activeSlPrice : slPrice;
  const chartTpPrice = activeTrade ? activeTpPrice : tpPrice;
  // Граница отмены рисуется отдельно (свой цвет), пока нет открытой позиции.
  const chartCancelPrice = activeTrade ? null : cancelPrice;
  const chartDirection = activeTrade
    ? (String(activeTrade.direction ?? "").toUpperCase() === "SHORT" ? "SHORT" : "LONG")
    : side;

  const orderBusy = order != null && (order.status === "pending" || order.status === "claimed");
  const clearOrderIfIdle = () => {
    if (!orderBusy) setOrder(null);
    setSubmitError(null);
  };

  const aiImageUrl = useMemo(() => (aiBlob ? URL.createObjectURL(aiBlob) : null), [aiBlob]);
  useEffect(() => {
    if (!aiImageUrl) return;
    return () => URL.revokeObjectURL(aiImageUrl);
  }, [aiImageUrl]);
  const canShareAi = canShareAiBlob(aiBlob);

  const prepareAiAnalysis = async (): Promise<{ blob: Blob; prompt: string } | null> => {
    setAiPanelOpen(true);
    setAiBusy(true);
    setAiError(null);
    setAiParseError(null);
    setAiCopied(null);
    setAiRec(null);
    setAiApplied(null);
    setAiBlob(null);
    setAiPrompt("");
    setAiAnswer("");
    setAiApiError(null);
    setAiApiMeta(null);
    storageRemove(MANUAL_IMAGE_KEY);
    try {
      const svg = aiChartRef.current;
      if (!svg) throw new Error("График ещё не отрисован — дождитесь загрузки свечей.");
      const currentData = data?.timeframe === timeframe ? data : null;
      if (!currentData || currentData.candles.length === 0) {
        throw new Error("График ещё загружается — нажмите «AI-разбор» через секунду.");
      }
      const basis = livePrice ?? currentData.indicators?.last_close ?? currentData.candles[currentData.candles.length - 1]?.close ?? null;
      const otherTfs = TIMEFRAMES.filter((tf) => tf !== timeframe);
      const settled = await Promise.allSettled(otherTfs.map((tf) => fetchMarketCandles(symbol, tf)));
      const tfSummaries = [
        { timeframe, indicators: currentData.indicators ?? null, lastClose: basis },
        ...settled.map((r, idx) => {
          const tf = otherTfs[idx];
          if (r.status !== "fulfilled") return { timeframe: tf, indicators: null, lastClose: null };
          const resp = r.value;
          const lastClose = resp.indicators?.last_close ?? resp.candles[resp.candles.length - 1]?.close ?? null;
          return { timeframe: tf, indicators: resp.indicators ?? null, lastClose };
        }),
      ];
      const prompt = buildAiPrompt({
        symbol,
        timeframe,
        currentPrice: basis,
        candles: currentData.candles,
        indicators: currentData.indicators ?? null,
        tfSummaries,
      });
      const blob = await exportChartSvgToPng(svg, {
        title: `${symbol} · ${timeframe}`,
        subtitle: `Цена $${fmtPrice(basis)} · ${new Date().toLocaleString("ru-RU")}`,
      });
      setAiPrompt(prompt);
      setAiBlob(blob);
      try {
        const dataUrl = await blobToDataUrl(blob);
        saveManualImage(symbol, timeframe, dataUrl);
      } catch {
        // Не критично: при перезагрузке скриншот можно подготовить заново.
      }
      return { blob, prompt };
    } catch (e) {
      setAiError(friendlyError(e));
      return null;
    } finally {
      setAiBusy(false);
    }
  };

  const downloadAiImage = () => {
    if (!aiBlob) return;
    const url = URL.createObjectURL(aiBlob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${symbol}_${timeframe}_ai.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const copyAiImage = async () => {
    if (!aiBlob) return;
    if (typeof ClipboardItem === "undefined" || !navigator.clipboard?.write) {
      setAiError("Копирование картинки в буфер не поддерживается этим браузером — используйте «Скачать PNG».");
      return;
    }
    try {
      await navigator.clipboard.write([new ClipboardItem({ "image/png": aiBlob })]);
      setAiError(null);
      setAiCopied("image");
    } catch {
      setAiError("Браузер не разрешил скопировать PNG. На телефоне проще «Скачать PNG» или «Поделиться».");
    }
  };

  const copyAiPrompt = async () => {
    if (!aiPrompt) return;
    const ok = await copyTextToClipboard(aiPrompt);
    if (ok) {
      setAiError(null);
      setAiCopied("prompt");
    } else {
      setAiError("Не удалось скопировать промпт — выделите текст в поле и скопируйте вручную.");
    }
  };

  const shareAiImage = async () => {
    if (!aiBlob) return;
    const imageFile = new File([aiBlob], `${symbol}_${timeframe}_ai.png`, { type: "image/png" });
    const promptFile = new File(
      [aiPrompt || ""],
      `${symbol}_${timeframe}_prompt.txt`,
      { type: "text/plain" },
    );
    const title = `${symbol} ${timeframe} — график и промпт`;
    const shareFiles = async (files: File[], includeText: boolean): Promise<void> => {
      if (typeof navigator.share !== "function") throw new Error("share_unsupported");
      const data: ShareData = {
        files,
        title,
        ...(includeText && aiPrompt ? { text: aiPrompt } : {}),
      };
      if (typeof navigator.canShare === "function" && !navigator.canShare(data)) {
        throw new Error("share_unsupported");
      }
      await navigator.share(data);
    };
    const attempts: Array<() => Promise<void>> = aiPrompt
      ? [
          // Основной вариант: PNG + промпт текстом — так его сразу можно отправить в чат Claude.
          () => shareFiles([imageFile], true),
          // Если приложение умеет принимать только файлы — PNG + TXT с промптом.
          () => shareFiles([imageFile, promptFile], true),
          () => shareFiles([imageFile, promptFile], false),
        ]
      : [() => shareFiles([imageFile], false)];
    try {
      for (const attempt of attempts) {
        try {
          await attempt();
          setAiError(null);
          return;
        } catch (e) {
          if ((e as Error)?.name === "AbortError") return;
          // «share_unsupported» или отказ конкретного формата — пробуем следующий вариант.
        }
      }
      setAiError("Не удалось открыть «Поделиться» — скачайте PNG и скопируйте промпт.");
    } catch (e) {
      if ((e as Error)?.name === "AbortError") return;
      setAiError("Не удалось открыть «Поделиться» — скачайте PNG и скопируйте промпт.");
    }
  };

  const applyAiRawAnswer = (rawAnswer: string, sourceLabel = "Claude") => {
    setAiParseError(null);
    setAiApplied(null);
    const { rec, error } = parseAiRecommendation(rawAnswer);
    if (error || !rec) {
      setAiRec(null);
      setAiParseError(error ?? "Не удалось разобрать ответ.");
      return;
    }
    setAiRec(rec);
    if (rec.direction === "WAIT") {
      setAiApplied(`${sourceLabel} советует воздержаться (WAIT) — форма не изменена.`);
      return;
    }
    if (rec.sl == null || rec.tp == null) {
      setAiParseError("В ответе нет SL/TP.");
      return;
    }
    const nextOrderType: ManualOrderType = rec.orderType ?? orderType;
    let nextLimitPrice: number | null = null;
    if (nextOrderType === "limit") {
      nextLimitPrice = rec.limitPrice ?? rec.entry ?? (orderType === "limit" ? limitNum : null);
      if (nextLimitPrice == null || nextLimitPrice <= 0) {
        setAiParseError(
          "Claude выбрал лимитный ордер, но не указал цену лимита/entry. " +
          "Попросите указать конкретную цену входа или введите её вручную.",
        );
        return;
      }
    }
    const formBasis = nextOrderType === "limit" ? nextLimitPrice : currentPrice;
    if (formBasis == null || formBasis <= 0) {
      setAiParseError("Не удалось определить цену для расчёта процентов SL/TP. Задайте цену лимита или дождитесь текущей цены.");
      return;
    }
    let nextSlPct: number;
    let nextTpPct: number;
    if (rec.direction === "LONG") {
      if (!(rec.sl < formBasis)) {
        setAiParseError(`SL $${fmtPrice(rec.sl)} должен быть ниже цены входа $${fmtPrice(formBasis)} для LONG.`);
        return;
      }
      if (!(rec.tp > formBasis)) {
        setAiParseError(`TP $${fmtPrice(rec.tp)} должен быть выше цены входа $${fmtPrice(formBasis)} для LONG.`);
        return;
      }
      nextSlPct = ((formBasis - rec.sl) / formBasis) * 100;
      nextTpPct = ((rec.tp - formBasis) / formBasis) * 100;
    } else {
      if (!(rec.sl > formBasis)) {
        setAiParseError(`SL $${fmtPrice(rec.sl)} должен быть выше цены входа $${fmtPrice(formBasis)} для SHORT.`);
        return;
      }
      if (!(rec.tp < formBasis)) {
        setAiParseError(`TP $${fmtPrice(rec.tp)} должен быть ниже цены входа $${fmtPrice(formBasis)} для SHORT.`);
        return;
      }
      nextSlPct = ((rec.sl - formBasis) / formBasis) * 100;
      nextTpPct = ((formBasis - rec.tp) / formBasis) * 100;
    }
    if (!(nextSlPct > 0 && nextSlPct < 100 && nextTpPct > 0 && nextTpPct < 100)) {
      setAiParseError("Получились некорректные % SL/TP — проверьте цены в ответе Claude.");
      return;
    }
    if (nextOrderType === "limit" && nextLimitPrice != null) {
      setOrderType("limit");
      setLimitPrice(String(nextLimitPrice));
    } else {
      setOrderType("market");
    }
    const nextLimitTtlSec = nextOrderType === "limit" ? rec.cancelAfterSec : null;
    setLimitTtlSec(nextLimitTtlSec);
    setInvalidationText(nextOrderType === "limit" ? rec.invalidation : "");
    setInvalidationConditions(nextOrderType === "limit" ? rec.invalidationConditions : []);
    setSide(rec.direction);
    setSlPct(String(Number(nextSlPct.toFixed(4))));
    setTpPct(String(Number(nextTpPct.toFixed(4))));
    const orderTypeText = nextOrderType === "limit"
      ? `лимит $${fmtPrice(nextLimitPrice)}`
      : "рынок";
    const ttlText = nextLimitTtlSec != null
      ? `, отмена лимита через ${formatDurationSec(nextLimitTtlSec)} (по ${sourceLabel})`
      : "";
    const invText = nextOrderType === "limit" && rec.invalidationConditions.length > 0
      ? `, доп. отмена: ${formatManualInvalidationConditions(rec.invalidationConditions)}`
      : "";
    setAiApplied(`Подставлено: ${rec.direction}, ${orderTypeText}${ttlText}${invText}, SL ${nextSlPct.toFixed(2)}% ($${fmtPrice(rec.sl)}), TP ${nextTpPct.toFixed(2)}% ($${fmtPrice(rec.tp)}) от $${fmtPrice(formBasis)}. Проверьте вручную и отправьте ордер.`);
    if (!orderBusy) setOrder(null);
    setSubmitError(null);
  };

  const applyAiAnswer = () => {
    applyAiRawAnswer(aiAnswer, "Claude");
  };

  const runAiApiAnalysis = async () => {
    setAiApiError(null);
    setAiApiMeta(null);
    setAiParseError(null);
    setAiApplied(null);
    setAiApiBusy(true);
    try {
      // Если скриншот и промпт ещё не подготовлены (или пользователь хочет
      // разобрать новый график), готовим их тем же кодом, что и ручной путь.
      let blob = aiBlob;
      let prompt = aiPrompt;
      if (!blob || !prompt.trim()) {
        const prepared = await prepareAiAnalysis();
        if (!prepared) return;
        blob = prepared.blob;
        prompt = prepared.prompt;
      }
      const imageDataUrl = await blobToDataUrl(blob);
      const provider = aiApi.provider;
      const r = await analyzeManualOrderAi({
        prompt,
        image_data_url: imageDataUrl,
        provider,
        ...(aiApi.apiKey.trim() ? { api_key: aiApi.apiKey.trim() } : {}),
        ...(aiApi.model.trim() ? { model: aiApi.model.trim() } : {}),
      });
      const text = String(r.text ?? "").trim();
      if (!text) throw new Error("Провайдер вернул пустой ответ.");
      const providerLabel = AI_API_PROVIDER_INFO[provider]?.label ?? provider;
      setAiAnswer(text);
      setAiApiMeta(`${providerLabel} · ${r.model || aiApi.model}`);
      // Автоматически разбираем ответ и подставляем параметры в форму.
      // Ордер при этом НЕ отправляется — пользователь проверяет и отправляет сам.
      applyAiRawAnswer(text, providerLabel);
    } catch (e) {
      setAiApiError(friendlyError(e));
    } finally {
      setAiApiBusy(false);
    }
  };
  const formValid = modeEnabled && volumeNum != null && slNum != null && tpNum != null
    && limitValid
    && volumeNum > 0 && slNum > 0 && slNum < 100 && tpNum > 0 && tpNum < 100
    && !submitting && !orderBusy;

  // Опрос статуса очереди/исполнения. Диалог не закрывается и не открывается
  // сам: после закрытия сделки по TP/SL ручной вход больше не повторяется.
  useEffect(() => {
    if (!order || (order.status !== "pending" && order.status !== "claimed")) return;
    let cancelled = false;
    let openedNotified = false;
    const id = window.setInterval(async () => {
      try {
        const r = await fetchManualOrder(order.id);
        if (cancelled) return;
        setOrder((prev) => {
          if (!prev || prev.id !== r.order.id) return prev;
          return r.order;
        });
        if (r.order.status === "done" && !openedNotified) {
          openedNotified = true;
          onOpenedRef.current?.();
        }
      } catch {
        // Не роняем диалог из-за временного сбоя опроса.
      }
    }, 1000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [order?.id, order?.status]);

  const commitSl = () => {
    const n = parsePositive(slPct);
    if (n == null || n >= 100) setSlPct(String(DEFAULT_SL_PCT));
    else setSlPct(String(Number(n.toFixed(4))));
  };
  const commitTp = () => {
    const n = parsePositive(tpPct);
    if (n == null || n >= 100) setTpPct(String(DEFAULT_TP_PCT));
    else setTpPct(String(Number(n.toFixed(4))));
  };

  const submit = async () => {
    if (!formValid) return;
    setSubmitError(null);
    setSubmitting(true);
    try {
      const r = await createManualOrder({
        symbol,
        side,
        volume_usd: Number(volumeNum),
        sl_pct: Number(slNum),
        tp_pct: Number(tpNum),
        order_type: orderType,
        ...(orderType === "limit" && limitNum != null
          ? { limit_price: Number(limitNum) }
          : {}),
        ...(orderType === "limit" && limitTtlSec != null
          ? { ttl_sec: limitTtlSec }
          : {}),
        ...(orderType === "limit" && invalidationText.trim()
          ? { invalidation: invalidationText.trim() }
          : {}),
        ...(orderType === "limit" && invalidationConditions.length > 0
          ? { invalidation_conditions: invalidationConditions }
          : {}),
      });
      setOrder(r.order);
      setOrderSubmitted(true);
    } catch (e) {
      setSubmitError(friendlyError(e));
    } finally {
      setSubmitting(false);
    }
  };

  const cancelOrder = async () => {
    if (!order || (order.status !== "pending" && order.status !== "claimed")) return;
    setSubmitError(null);
    setCancelling(true);
    try {
      const r = await cancelManualOrder(order.id);
      setOrder(r.order);
    } catch (e) {
      setSubmitError(friendlyError(e));
    } finally {
      setCancelling(false);
    }
  };

  const statusBadge = (() => {
    if (!order) return null;
    const stage = order.result && typeof order.result === "object"
      ? (order.result as Record<string, unknown>).stage
      : null;
    switch (order.status) {
      case "pending":
        return <Badge variant="secondary" className="text-xs">⏳ В очереди — ждёт бота</Badge>;
      case "claimed":
        if (stage === "limit_placed") {
          return <Badge variant="secondary" className="text-xs">⏳ Лимит на бирже — ждём исполнения</Badge>;
        }
        return <Badge variant="secondary" className="text-xs">⚙️ Бот исполняет заявку…</Badge>;
      case "done":
        return <Badge className="border-emerald-500/40 bg-emerald-600/20 text-xs text-emerald-300">✓ Позиция открыта</Badge>;
      case "failed":
        return <Badge variant="destructive" className="text-xs">✕ Не исполнен</Badge>;
      case "cancelled":
        return <Badge variant="outline" className="text-xs">Отменён</Badge>;
      default:
        return <Badge variant="outline" className="text-xs">{order.status}</Badge>;
    }
  })();

  const orderResult = order?.result && typeof order.result === "object"
    ? order.result as Record<string, unknown>
    : null;
  const canCancelOrder = order != null && (
    order.status === "pending"
    || (order.status === "claimed" && (
      order.order_type === "limit" || orderResult?.stage === "limit_placed"
    ))
  );

  const chartSection = (
    <div className={chartFullscreen ? "flex min-h-0 flex-1 flex-col gap-2" : "contents"}>
      <div className="flex flex-wrap items-center gap-2">
        <span
          className="rounded-md border border-zinc-600 bg-zinc-800 px-2.5 py-1.5 font-mono text-sm font-bold tracking-wide text-white"
          title="Торговая пара"
        >
          {symbol}
        </span>
        <div className="flex overflow-hidden rounded-lg border border-zinc-700">
          {TIMEFRAMES.map((tf) => (
            <button
              key={tf}
              type="button"
              onClick={() => setTimeframe(tf)}
              className={`px-3 py-1.5 text-xs font-semibold transition ${
                timeframe === tf
                  ? "bg-zinc-100 text-zinc-900"
                  : "bg-zinc-900 text-zinc-300 hover:bg-zinc-800"
              }`}
            >
              {tf}
            </button>
          ))}
        </div>
        <Button
          size="sm"
          variant="outline"
          onClick={() => void loadCandles(timeframe)}
          disabled={loading}
          className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
        >
          <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          Обновить
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={() => setChartFullscreen((v) => !v)}
          className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
          title={chartFullscreen ? "Свернуть график" : "Развернуть график на весь экран"}
        >
          {chartFullscreen ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            if (chartFullscreen) setChartFullscreen(false);
            void prepareAiAnalysis();
          }}
          disabled={aiBusy || loading || candles.length === 0}
          className="border-violet-700/70 bg-violet-950/30 text-violet-200 hover:bg-violet-900/40"
          title="Подготовить чистый скриншот и промпт для бесплатного разбора в Claude"
        >
          {aiBusy
            ? <RefreshCw className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            : <Sparkles className="mr-1.5 h-3.5 w-3.5" />}
          AI-разбор
        </Button>
        <div className="ml-auto flex flex-wrap items-center gap-2 text-xs">
          {currentPrice != null && (
            <span
              className="rounded-md border border-zinc-400/60 bg-zinc-100 px-2 py-0.5 font-mono text-[11px] font-bold text-zinc-900"
              title="Текущая цена (mark price)"
            >
              Цена ${fmtPrice(currentPrice)}
            </span>
          )}
          <span className="inline-flex items-center gap-1 text-zinc-400">
            <Activity className="h-3.5 w-3.5" />
            Сила тренда (ADX):
          </span>
          <span className={`rounded-full border px-2 py-0.5 font-mono text-[11px] ${trendInfo.cls}`}>
            {indicators?.adx != null ? indicators.adx.toFixed(1) : "—"} · {trendInfo.label}
          </span>
        </div>
      </div>

      {loading && candles.length === 0 ? (
        <div className={chartFullscreen ? "flex min-h-0 flex-1 items-center justify-center rounded-lg border border-zinc-800 bg-zinc-950 text-sm text-zinc-500" : "flex h-[300px] items-center justify-center rounded-lg border border-zinc-800 bg-zinc-950 text-sm text-zinc-500"}>
          <RefreshCw className="mr-2 h-4 w-4 animate-spin" /> Загрузка свечей…
        </div>
      ) : loadError ? (
        <div className="rounded-lg border border-red-800/70 bg-red-950/30 px-3 py-3 text-sm text-red-300">
          Не удалось загрузить свечи: {loadError}
        </div>
      ) : (
        <>
          {activeTrade && (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md border border-zinc-800 bg-zinc-950/80 px-2.5 py-1.5 text-[11px]">
              <span className="text-zinc-500">Активная нога на графике:</span>
              <span className={`font-semibold ${chartDirection === "LONG" ? "text-emerald-300" : "text-red-300"}`}>
                {chartDirection}
              </span>
              {activeTrade.entry_price != null && (
                <span className="font-mono text-zinc-300">вход ${fmtPrice(positivePrice(activeTrade.entry_price))}</span>
              )}
              {activeSlPrice != null && (
                <span className="font-mono text-red-300">SL ${fmtPrice(activeSlPrice)}</span>
              )}
              {activeTpPrice != null && (
                <span className="font-mono text-emerald-300">TP ${fmtPrice(activeTpPrice)}</span>
              )}
              {Number(activeTrade.chain_depth) > 1 && (
                <span className="text-amber-300">нога #{Number(activeTrade.chain_depth)}</span>
              )}
              {loading && (
                <span className="inline-flex items-center gap-1 text-zinc-500">
                  <RefreshCw className="h-3 w-3 animate-spin" /> обновление…
                </span>
              )}
            </div>
          )}
          <CandleChart
            candles={candles}
            slPrice={chartSlPrice}
            tpPrice={chartTpPrice}
            currentPrice={currentPrice}
            limitPrice={orderType === "limit" ? limitNum : null}
            cancelPrice={chartCancelPrice}
            fullscreen={chartFullscreen}
            svgOutRef={aiChartRef}
          />
        </>
      )}
    </div>
  );
  return (
    <div
      ref={dialogScrollRef}
      className="fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-black/75 p-3 sm:items-center sm:p-6"
      onClick={closeDialog}
      onScroll={(e) => {
        if (scrollRestorePendingRef.current != null) return;
        latestScrollTopRef.current = e.currentTarget.scrollTop;
        if (scrollSaveTimerRef.current != null) return;
        scrollSaveTimerRef.current = window.setTimeout(() => {
          scrollSaveTimerRef.current = null;
          saveManualScroll(symbol, latestScrollTopRef.current);
        }, 200);
      }}
    >
      <div
        className="my-auto w-full max-w-5xl rounded-xl border border-zinc-700 bg-zinc-900 text-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800 px-4 py-3 sm:px-5">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-lg font-bold">{symbol}</h2>
            <span className="rounded bg-zinc-800 px-2 py-0.5 text-[11px] text-zinc-300">
              Ручной одноразовый вход
            </span>
            {currentPrice != null && (
              <span className="font-mono text-sm font-semibold text-zinc-100">${fmtPrice(currentPrice)}</span>
            )}
          </div>
          <button
            type="button"
            onClick={closeDialog}
            className="rounded p-1.5 text-zinc-400 transition hover:bg-zinc-800 hover:text-white"
            title="Закрыть"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-4 p-4 sm:p-5">
          {!modeEnabled && (
            <div className="flex items-start gap-2 rounded-md border border-amber-700/60 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>
                График доступен всегда, но отправка ручного ордера разрешена только в глобальном режиме
                <b> «Ручной»</b> режима флота (сейчас выбран другой режим).
              </span>
            </div>
          )}

          {chartFullscreen ? (
            <div className="chart-fullscreen-overlay">
              {chartSection}
            </div>
          ) : (
            chartSection
          )}

          {!chartFullscreen && aiPanelOpen && (
            <div className="rounded-xl border border-violet-700/60 bg-violet-950/20 p-3 sm:p-4">
              <div className="flex flex-wrap items-center gap-2">
                <Sparkles className="h-4 w-4 text-violet-300" />
                <div className="text-sm font-semibold text-violet-100">AI-разбор: Claude вручную или бесплатный API</div>
                <button
                  type="button"
                  onClick={() => setAiPanelOpen(false)}
                  className="ml-auto rounded p-1 text-zinc-400 transition hover:bg-zinc-800 hover:text-white"
                  title="Скрыть панель"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <p className="mt-1 text-[11px] text-zinc-400">
                Ручной путь (как раньше): нажмите «AI-разбор», затем «Поделиться PNG + промпт» и отправьте их в приложение Claude.
                Вставьте ответ сюда — направление, тип ордера (рынок/лимит), цену лимита, TTL и % SL/TP дашборд подставит в форму.
                Дополнительно ниже можно включить автоматический бесплатный API-разбор: тот же скриншот и промпт уйдут
                Gemini / OpenRouter / Groq, ответ сам подставится в форму. Ордер в обоих случаях вы проверяете и отправляете вручную.
              </p>

              {aiBusy && (
                <div className="mt-3 flex items-center gap-2 text-xs text-violet-200">
                  <RefreshCw className="h-3.5 w-3.5 animate-spin" /> Готовлю скриншот и промпт…
                </div>
              )}

              {aiError && (
                <div className="mt-2 rounded-md border border-red-800/70 bg-red-950/30 px-3 py-2 text-xs text-red-300">
                  {aiError}
                </div>
              )}

              <div className="mt-3 rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <div className="text-xs font-semibold text-zinc-200">Автоматический API-разбор (бесплатно, опционально)</div>
                  <span className="rounded-full border border-violet-500/40 bg-violet-500/10 px-2 py-0.5 text-[10px] text-violet-200">
                    без автоотправки ордера
                  </span>
                </div>
                <p className="mt-1 text-[10px] leading-relaxed text-zinc-500">
                  Ключ хранится только в localStorage этого браузера и не коммитится. Если поле ключа пустое, сервер возьмёт
                  GEMINI_API_KEY / OPENROUTER_API_KEY / GROQ_API_KEY из .env (если он там задан). Кнопка ниже сама подготовит
                  скриншот и промпт, если они ещё не готовы.
                </p>
                <div className="mt-2 grid gap-2 sm:grid-cols-3">
                  <label className="block text-[11px] text-zinc-400">
                    Провайдер
                    <select
                      value={aiApi.provider}
                      onChange={(e) => {
                        const provider = e.target.value as ManualAiProvider;
                        setAiApi((prev) => {
                          const prevDefault = AI_API_PROVIDER_INFO[prev.provider].defaultModel;
                          const nextDefault = AI_API_PROVIDER_INFO[provider].defaultModel;
                          const model = !prev.model.trim() || prev.model.trim() === prevDefault
                            ? nextDefault
                            : prev.model;
                          return { ...prev, provider, model };
                        });
                        setAiApiError(null);
                      }}
                      className="mt-1 w-full rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1.5 text-xs text-zinc-100 focus:border-violet-500 focus:outline-none"
                    >
                      {(Object.keys(AI_API_PROVIDER_INFO) as ManualAiProvider[]).map((p) => (
                        <option key={p} value={p}>{AI_API_PROVIDER_INFO[p].label}</option>
                      ))}
                    </select>
                  </label>
                  <label className="block text-[11px] text-zinc-400">
                    Модель
                    <input
                      type="text"
                      value={aiApi.model}
                      onChange={(e) => setAiApi((prev) => ({ ...prev, model: e.target.value }))}
                      placeholder={AI_API_PROVIDER_INFO[aiApi.provider].defaultModel}
                      className="mt-1 w-full rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1.5 font-mono text-xs text-zinc-100 focus:border-violet-500 focus:outline-none"
                    />
                  </label>
                  <label className="block text-[11px] text-zinc-400">
                    API-ключ (необязательно)
                    <input
                      type="password"
                      autoComplete="off"
                      value={aiApi.apiKey}
                      onChange={(e) => setAiApi((prev) => ({ ...prev, apiKey: e.target.value }))}
                      placeholder="пусто — ключ из .env на сервере"
                      className="mt-1 w-full rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1.5 font-mono text-xs text-zinc-100 focus:border-violet-500 focus:outline-none"
                    />
                  </label>
                </div>
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <Button
                    size="sm"
                    onClick={() => void runAiApiAnalysis()}
                    disabled={aiApiBusy || aiBusy || loading || candles.length === 0}
                    className="bg-violet-600 text-white hover:bg-violet-500"
                  >
                    {aiApiBusy
                      ? <RefreshCw className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                      : <Sparkles className="mr-1.5 h-3.5 w-3.5" />}
                    {aiApiBusy ? "Запрос к AI…" : "AI-анализ через API"}
                  </Button>
                  {aiApiMeta && (
                    <span className="text-[11px] text-violet-300">Ответ: {aiApiMeta}</span>
                  )}
                </div>
                {aiApiError && (
                  <div className="mt-2 rounded-md border border-red-800/70 bg-red-950/30 px-3 py-2 text-xs text-red-300">
                    {aiApiError}
                  </div>
                )}
              </div>

              {aiBlob && (
                <>
                  <div className="mt-3 grid gap-3 lg:grid-cols-2">
                    <div className="space-y-2">
                      <div className="text-xs font-semibold text-zinc-300">1. Скриншот</div>
                      {aiImageUrl && (
                        <img
                          src={aiImageUrl}
                          alt={`График ${symbol} ${timeframe}`}
                          className="max-h-56 w-full rounded-md border border-zinc-700 bg-zinc-950 object-contain"
                        />
                      )}
                      <div className="flex flex-wrap gap-2">
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={downloadAiImage}
                          className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
                        >
                          <Download className="mr-1.5 h-3.5 w-3.5" /> Скачать PNG
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => void copyAiImage()}
                          className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
                        >
                          <Copy className="mr-1.5 h-3.5 w-3.5" />
                          {aiCopied === "image" ? "PNG скопирован" : "Копировать PNG"}
                        </Button>
                        {canShareAi && (
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => void shareAiImage()}
                            className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
                          >
                            <Share2 className="mr-1.5 h-3.5 w-3.5" /> Поделиться PNG + промпт
                          </Button>
                        )}
                      </div>
                    </div>

                    <div className="space-y-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <div className="text-xs font-semibold text-zinc-300">2. Промпт</div>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => void copyAiPrompt()}
                          className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
                        >
                          <Copy className="mr-1.5 h-3.5 w-3.5" />
                          {aiCopied === "prompt" ? "Промпт скопирован" : "Копировать промпт"}
                        </Button>
                      </div>
                      <textarea
                        readOnly
                        value={aiPrompt}
                        className="h-32 w-full resize-none rounded-md border border-zinc-700 bg-zinc-950/80 p-2 font-mono text-[10px] leading-relaxed text-zinc-300"
                      />
                    </div>
                  </div>

                  <div className="mt-3 space-y-2 rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
                    <label className="block text-xs font-semibold text-zinc-300" htmlFor="manual-ai-answer">
                      3. Вставьте ответ Claude
                    </label>
                    <textarea
                      id="manual-ai-answer"
                      value={aiAnswer}
                      onChange={(e) => {
                        setAiAnswer(e.target.value);
                        setAiApplied(null);
                        setAiParseError(null);
                      }}
                      placeholder='Например: {"direction":"LONG","entry":...,"sl":...,"tp":...,"confidence":0.7,"reason":"..."}'
                      className="h-24 w-full resize-y rounded-md border border-zinc-700 bg-zinc-900 p-2 font-mono text-xs text-zinc-100 focus:border-violet-500 focus:outline-none"
                    />
                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        size="sm"
                        onClick={applyAiAnswer}
                        disabled={!aiAnswer.trim()}
                        className="bg-violet-600 text-white hover:bg-violet-500"
                      >
                        <Sparkles className="mr-1.5 h-3.5 w-3.5" /> Разобрать и подставить SL/TP
                      </Button>
                      {aiRec && (
                        <span className={`rounded-full border px-2 py-0.5 text-[11px] font-semibold ${
                          aiRec.direction === "LONG"
                            ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                            : aiRec.direction === "SHORT"
                              ? "border-red-500/40 bg-red-500/15 text-red-300"
                              : "border-zinc-600 bg-zinc-800 text-zinc-300"
                        }`}>
                          {aiRec.direction}
                        </span>
                      )}
                    </div>
                    {aiParseError && (
                      <div className="rounded-md border border-red-800/70 bg-red-950/30 px-3 py-2 text-xs text-red-300">
                        {aiParseError}
                      </div>
                    )}
                    {aiRec && (
                      <div className="rounded-md border border-zinc-800 bg-zinc-900/70 px-3 py-2 text-[11px] text-zinc-300">
                        <div className="flex flex-wrap gap-x-3 gap-y-1 font-mono">
                          {aiRec.orderType != null && (
                            <span className={aiRec.orderType === "limit" ? "text-amber-300" : "text-sky-300"}>
                              {aiRec.orderType === "limit" ? "LIMIT" : "MARKET"}
                            </span>
                          )}
                          {aiRec.entry != null && <span>entry ${fmtPrice(aiRec.entry)}</span>}
                          {aiRec.limitPrice != null && <span className="text-amber-300">limit ${fmtPrice(aiRec.limitPrice)}</span>}
                          {aiRec.sl != null && <span className="text-red-300">SL ${fmtPrice(aiRec.sl)}</span>}
                          {aiRec.tp != null && <span className="text-emerald-300">TP ${fmtPrice(aiRec.tp)}</span>}
                          {aiRec.cancelAfterSec != null && (
                            <span className="text-orange-300">отмена через {formatDurationSec(aiRec.cancelAfterSec)}</span>
                          )}
                          {aiRec.confidence != null && (
                            <span className="text-zinc-400">confidence {Math.round(aiRec.confidence * 100)}%</span>
                          )}
                        </div>
                        {aiRec.reason && <div className="mt-1 text-zinc-400">Причина: {aiRec.reason}</div>}
                        {aiRec.invalidation && <div className="mt-0.5 text-amber-300/90">Отмена: {aiRec.invalidation}</div>}
                        {aiRec.invalidationConditions.length > 0 && (
                          <div className="mt-0.5 font-mono text-[10px] text-orange-300">
                            Условия отмены: {formatManualInvalidationConditions(aiRec.invalidationConditions)}
                          </div>
                        )}
                      </div>
                    )}
                    {aiApplied && (
                      <div className="rounded-md border border-emerald-700/60 bg-emerald-950/20 px-3 py-2 text-[11px] text-emerald-200">
                        <CheckCircle2 className="mr-1 inline h-3.5 w-3.5" />
                        {aiApplied}
                      </div>
                    )}
                  </div>
                </>
              )}
            </div>
          )}

          {indicators && (
            <div className="grid grid-cols-2 gap-2 text-[11px] sm:grid-cols-4">
              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 px-2.5 py-1.5">
                <div className="text-zinc-500">Bollinger middle</div>
                <div className="font-mono text-amber-200">${fmtPrice(indicators.last_bb_middle)}</div>
              </div>
              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 px-2.5 py-1.5">
                <div className="text-zinc-500">Bollinger upper / lower</div>
                <div className="font-mono text-amber-200">
                  ${fmtPrice(indicators.last_bb_upper)} / ${fmtPrice(indicators.last_bb_lower)}
                </div>
              </div>
              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 px-2.5 py-1.5">
                <div className="text-zinc-500">EMA20 / EMA50</div>
                <div className="font-mono text-sky-300">
                  ${fmtPrice(indicators.last_ema20)} / ${fmtPrice(indicators.last_ema50)}
                </div>
              </div>
              <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 px-2.5 py-1.5">
                <div className="text-zinc-500">Объём последней свечи</div>
                <div className="font-mono text-zinc-300">
                  {candles.length ? Math.round(candles[candles.length - 1].volume).toLocaleString("ru-RU") : "—"}
                </div>
              </div>
            </div>
          )}

          <div className="rounded-xl border border-zinc-800 bg-zinc-950/60 p-3 sm:p-4">
            <div className="grid gap-4 lg:grid-cols-2">
              <div className="space-y-3">
                <div>
                  <div className="mb-1.5 text-xs font-semibold text-zinc-400">Тип ордера</div>
                  <div className="grid grid-cols-2 gap-2">
                    <button
                      type="button"
                      onClick={() => { setOrderType("market"); clearOrderIfIdle(); }}
                      className={`rounded-lg border-2 px-3 py-2 text-sm font-semibold transition ${
                        orderType === "market"
                          ? "border-sky-400 bg-sky-500/20 text-sky-200"
                          : "border-zinc-700 bg-zinc-900 text-zinc-400 hover:border-sky-600"
                      }`}
                    >
                      Рынок
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setOrderType("limit");
                        if (limitPrice.trim() === "" && currentPrice != null) {
                          setLimitPrice(fmtPrice(currentPrice));
                        }
                        clearOrderIfIdle();
                      }}
                      className={`rounded-lg border-2 px-3 py-2 text-sm font-semibold transition ${
                        orderType === "limit"
                          ? "border-amber-400 bg-amber-500/20 text-amber-200"
                          : "border-zinc-700 bg-zinc-900 text-zinc-400 hover:border-amber-600"
                      }`}
                    >
                      Лимит
                    </button>
                  </div>
                  {orderType === "limit" && (
                    <div className="mt-2">
                      <label className="mb-1 block text-xs font-semibold text-zinc-400" htmlFor="manual-limit-price">
                        Цена лимита (USDT)
                      </label>
                      <div className="flex items-center gap-2">
                        <input
                          id="manual-limit-price"
                          type="number"
                          inputMode="decimal"
                          min="0"
                          step="any"
                          value={limitPrice}
                          onChange={(e) => { setLimitPrice(e.target.value); clearOrderIfIdle(); }}
                          onBlur={() => {
                            const n = parsePositive(limitPrice);
                            if (n != null) setLimitPrice(fmtPrice(n));
                          }}
                          className="w-full rounded-md border border-amber-700/70 bg-zinc-900 px-3 py-2 font-mono text-sm text-amber-100 focus:border-amber-400 focus:outline-none"
                        />
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => {
                            if (currentPrice != null) setLimitPrice(fmtPrice(currentPrice));
                            clearOrderIfIdle();
                          }}
                          disabled={currentPrice == null}
                          className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
                          title="Подставить текущую цену"
                        >
                          Текущая
                        </Button>
                      </div>
                      {limitNum != null && (
                        <div className="mt-1 text-[11px] font-mono text-amber-300">
                          {`Лимит: $${fmtPrice(limitNum)}`}
                        </div>
                      )}
                      {limitCrossing && (
                        <div className="mt-1 text-[11px] text-amber-300">
                          {side === "LONG"
                            ? "Лимит на уровне/выше рынка — исполнится сразу как рыночный."
                            : "Лимит на уровне/ниже рынка — исполнится сразу как рыночный."}
                        </div>
                      )}
                      {limitTtlSec != null && (
                        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-amber-300">
                          <span>Отмена по рекомендации Claude: через {formatDurationSec(limitTtlSec)}</span>
                          <button
                            type="button"
                            onClick={() => setLimitTtlSec(null)}
                            className="text-zinc-400 underline decoration-dotted hover:text-zinc-200"
                          >
                            сбросить
                          </button>
                        </div>
                      )}
                      {invalidationConditions.length > 0 && (
                        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-orange-300">
                          <span>
                            Отмена до исполнения: {formatManualInvalidationConditions(invalidationConditions)}
                          </span>
                          <button
                            type="button"
                            onClick={() => setInvalidationConditions([])}
                            className="text-zinc-400 underline decoration-dotted hover:text-zinc-200"
                          >
                            сбросить
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </div>

                <div>
                  <div className="mb-1.5 text-xs font-semibold text-zinc-400">Направление</div>
                  <div className="grid grid-cols-2 gap-2">
                    <button
                      type="button"
                      onClick={() => setSide("LONG")}
                      className={`flex items-center justify-center gap-2 rounded-lg border-2 px-3 py-2.5 text-sm font-bold transition ${
                        side === "LONG"
                          ? "border-emerald-400 bg-emerald-500/20 text-emerald-200"
                          : "border-zinc-700 bg-zinc-900 text-zinc-400 hover:border-emerald-600"
                      }`}
                    >
                      <TrendingUp className="h-4 w-4" /> Buy / LONG
                    </button>
                    <button
                      type="button"
                      onClick={() => setSide("SHORT")}
                      className={`flex items-center justify-center gap-2 rounded-lg border-2 px-3 py-2.5 text-sm font-bold transition ${
                        side === "SHORT"
                          ? "border-red-400 bg-red-500/20 text-red-200"
                          : "border-zinc-700 bg-zinc-900 text-zinc-400 hover:border-red-600"
                      }`}
                    >
                      <TrendingDown className="h-4 w-4" /> Sell / SHORT
                    </button>
                  </div>
                </div>

                <div>
                  <label className="mb-1 block text-xs font-semibold text-zinc-400" htmlFor="manual-volume">
                    Объём позиции (нотионал, USDT)
                  </label>
                  <div className="flex items-center gap-2">
                    <input
                      id="manual-volume"
                      type="number"
                      inputMode="decimal"
                      min="0"
                      step="10"
                      value={volume}
                      onChange={(e) => { setVolume(e.target.value); clearOrderIfIdle(); }}
                      onBlur={() => {
                        const n = parsePositive(volume);
                        setVolume(String(n != null ? Number(n.toFixed(2)) : DEFAULT_VOLUME_USD));
                      }}
                      className="w-full rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 font-mono text-sm text-zinc-100 focus:border-sky-500 focus:outline-none"
                    />
                    <span className="text-sm text-zinc-400">USDT</span>
                  </div>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {[50, 100, 500, 1000].map((v) => (
                      <button
                        key={v}
                        type="button"
                        onClick={() => { setVolume(String(v)); clearOrderIfIdle(); }}
                        className="rounded border border-zinc-700 bg-zinc-900 px-2 py-0.5 text-[11px] text-zinc-300 hover:bg-zinc-800"
                      >
                        ${v}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              <div className="space-y-3">
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-zinc-400" htmlFor="manual-sl">
                      Стоп-лосс (SL), %
                    </label>
                    <input
                      id="manual-sl"
                      type="number"
                      inputMode="decimal"
                      min="0"
                      max="100"
                      step="0.1"
                      value={slPct}
                      onChange={(e) => { setSlPct(e.target.value); clearOrderIfIdle(); }}
                      onBlur={commitSl}
                      className="w-full rounded-md border border-red-800/70 bg-zinc-900 px-3 py-2 font-mono text-sm text-red-200 focus:border-red-500 focus:outline-none"
                    />
                    {slPrice != null && (
                      <div className="mt-1 text-[11px] font-mono text-red-300">
                        {`SL $${fmtPrice(slPrice)}`}
                      </div>
                    )}
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-zinc-400" htmlFor="manual-tp">
                      Тейк-профит (TP), %
                    </label>
                    <input
                      id="manual-tp"
                      type="number"
                      inputMode="decimal"
                      min="0"
                      max="100"
                      step="0.1"
                      value={tpPct}
                      onChange={(e) => { setTpPct(e.target.value); clearOrderIfIdle(); }}
                      onBlur={commitTp}
                      className="w-full rounded-md border border-emerald-800/70 bg-zinc-900 px-3 py-2 font-mono text-sm text-emerald-200 focus:border-emerald-500 focus:outline-none"
                    />
                    {tpPrice != null && (
                      <div className="mt-1 text-[11px] font-mono text-emerald-300">
                        {`TP $${fmtPrice(tpPrice)}`}
                      </div>
                    )}
                  </div>
                </div>
                {cancelInfoText != null && (
                  <div className="rounded-md border border-orange-700/50 bg-orange-900/20 px-3 py-2 text-[11px] text-orange-100">
                    <div className="font-semibold">Цена отмены (если не исполнится):</div>
                    <div className="mt-0.5 font-mono">{cancelInfoText}</div>
                    {orderInvalidationConditions.length > 0 && (
                      <div className="mt-1 text-amber-200/90">
                        Доп. отмена до исполнения: {formatManualInvalidationConditions(orderInvalidationConditions)}
                      </div>
                    )}
                    {orderInvalidationConditions.length === 0 && orderInvalidationText && (
                      <div className="mt-1 text-amber-200/90">Условие отмены: {orderInvalidationText}</div>
                    )}
                    {(sourceStatusLabel != null || placedAt != null) && (
                      <div className="mt-1 text-zinc-400">
                        {sourceStatusLabel != null ? `Ордер: ${sourceStatusLabel}` : ""}
                        {sourceStatusLabel != null && placedAt != null ? " · " : ""}
                        {placedAt != null ? `Поставлен: ${fmtKyivShort(placedAt)}` : ""}
                      </div>
                    )}
                  </div>
                )}

                <div className="space-y-1.5 rounded-lg border border-zinc-800 bg-zinc-900/70 p-3 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-zinc-400">Потеря при SL</span>
                    <span className="font-mono font-semibold text-red-300">
                      {lossUsd != null ? `−$${Math.abs(lossUsd).toFixed(2)} USDT` : "—"}
                      {slPrice != null ? ` · ${side === "LONG" ? "ниже" : "выше"} $${fmtPrice(slPrice)}` : ""}
                    </span>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-zinc-400">Прибыль при TP</span>
                    <span className="font-mono font-semibold text-emerald-300">
                      {profitUsd != null ? `+$${profitUsd.toFixed(2)} USDT` : "—"}
                      {tpPrice != null ? ` · ${side === "LONG" ? "выше" : "ниже"} $${fmtPrice(tpPrice)}` : ""}
                    </span>
                  </div>
                  <div className="text-[11px] text-zinc-500">
                    {orderType === "limit"
                      ? "Предпросмотр от цены лимита; после исполнения SL/TP пересчитываются от фактической цены входа."
                      : "Расчёт от текущей цены; фактический вход — по рынку, SL/TP пересчитываются от цены исполнения."}
                  </div>
                </div>
              </div>
            </div>

            <div className="mt-4 flex flex-col gap-2 border-t border-zinc-800 pt-3 sm:flex-row sm:items-center sm:justify-between">
              <p className="text-[11px] text-zinc-500">
                {orderType === "limit"
                  ? `Лимит встанет на бирже по указанной цене и будет ждать исполнения или отмены${limitTtlSec != null ? ` (отмена через ${formatDurationSec(limitTtlSec)} по рекомендации Claude)` : ""}. Вход одноразовый: после исполнения TP1 закрывает 100% позиции, далее работает обычная логика бота; после закрытия вход не переоткрывается.`
                  : "Вход одноразовый: TP1 закрывает 100% позиции. После SL дальше работает обычная reverse-цепочка, expiry и min-profit логика бота. После закрытия вход не переоткрывается автоматически."}
              </p>
              <Button
                size="sm"
                onClick={() => void submit()}
                disabled={!formValid}
                className={side === "LONG" ? "bg-emerald-600 text-white hover:bg-emerald-500" : "bg-red-600 text-white hover:bg-red-500"}
              >
                {(submitting || (orderBusy && orderResult?.stage !== "limit_placed"))
                  ? <RefreshCw className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  : null}
                {submitting
                  ? "Отправка…"
                  : orderBusy
                    ? (order?.status === "pending"
                        ? "Ожидание бота…"
                        : orderResult?.stage === "limit_placed"
                          ? "Лимит на бирже…"
                          : "Отправка…")
                    : orderType === "limit"
                      ? side === "LONG"
                        ? `Лимит LONG · $${volumeNum ?? "—"}`
                        : `Лимит SHORT · $${volumeNum ?? "—"}`
                      : side === "LONG"
                        ? `Открыть LONG · $${volumeNum ?? "—"}`
                        : `Открыть SHORT · $${volumeNum ?? "—"}`}
              </Button>
            </div>

            {submitError && (
              <div className="mt-3 rounded-md border border-red-800/70 bg-red-950/30 px-3 py-2 text-xs text-red-300">
                {submitError}
              </div>
            )}

            {order && (
              <div className={`mt-3 rounded-md border px-3 py-2 text-xs ${
                order.status === "done"
                  ? "border-emerald-700/60 bg-emerald-950/20 text-emerald-200"
                  : order.status === "failed"
                    ? "border-red-800/70 bg-red-950/30 text-red-300"
                    : "border-zinc-700 bg-zinc-900/70 text-zinc-300"
              }`}>
                <div className="flex flex-wrap items-center gap-2">
                  {statusBadge}
                  <span className="font-mono text-zinc-400">заявка #{order.id}</span>
                  <span className="text-zinc-400">
                    {(order.order_type || "market") === "limit" ? "LIMIT" : "MARKET"}
                    {order.limit_price != null ? ` @ $${fmtPrice(order.limit_price)}` : ""}
                    {" · "}{order.side} · ${order.volume_usd} · SL {order.sl_pct}% · TP {order.tp_pct}%
                  </span>
                  {canCancelOrder && (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => void cancelOrder()}
                      disabled={cancelling || Boolean(order.cancel_requested)}
                      className="ml-auto h-7 border-red-700/70 px-2 text-[11px] text-red-300 hover:bg-red-950/40"
                    >
                      {cancelling || order.cancel_requested
                        ? <RefreshCw className="mr-1 h-3 w-3 animate-spin" />
                        : <X className="mr-1 h-3 w-3" />}
                      {order.cancel_requested ? "Отмена…" : "Отменить заявку"}
                    </Button>
                  )}
                </div>
                {order.cancel_requested && order.status === "claimed" && (
                  <div className="mt-1 text-[11px] text-amber-300">
                    Запрошена отмена — бот снимает ордер с биржи…
                  </div>
                )}
                {orderResult?.stage === "limit_placed" && order.status === "claimed" && (
                  <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-amber-200/90">
                    {orderResult.order_id != null && <span>биржевой ордер #{String(orderResult.order_id)}</span>}
                    {orderResult.limit_price != null && <span>лимит ${fmtPrice(Number(orderResult.limit_price))}</span>}
                    {orderResult.qty != null && <span>qty {String(orderResult.qty)}</span>}
                  </div>
                )}
                {order.status === "done" && orderResult && (
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-emerald-200/90">
                    <CheckCircle2 className="h-3.5 w-3.5" />
                    {orderResult.entry_price != null && <span>entry ${fmtPrice(Number(orderResult.entry_price))}</span>}
                    {orderResult.qty != null && <span>qty {String(orderResult.qty)}</span>}
                    {orderResult.sl_price != null && <span>SL ${fmtPrice(Number(orderResult.sl_price))}</span>}
                    {orderResult.tp1_price != null && <span>TP ${fmtPrice(Number(orderResult.tp1_price))}</span>}
                  </div>
                )}
                {order.note && (
                  <div className="mt-1 text-[11px] text-zinc-400">{order.note}</div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
