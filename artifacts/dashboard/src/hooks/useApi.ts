const ENV_API = import.meta.env.VITE_API_URL as string | undefined;

// По умолчанию ходим на ОТНОСИТЕЛЬНЫЙ /api: запрос уходит на тот же vite-сервер,
// который отдаёт дашборд, и проксируется в нужный API (см. vite.config.ts).
// Раньше дефолтом был абсолютный http://localhost:5000/api — из-за этого
// дашборд, открытый через SSH-туннель на нестандартном порту, показывал данные
// ЧУЖОГО стека: тот, что слушал этот порт локально. Относительный путь
// делает дашборд независимым от того, на каком порту он открыт.
let API = ENV_API || "/api";

// Таймаут на запрос. Без него «полуживое» соединение (оборванный SSH-туннель,
// потерянный пакет) оставляло fetch висеть минутами: кнопка Start/Stop
// показывала бесконечный спиннер, а панель LIVE — старые параметры, хотя запрос
// давно никуда не шёл. По таймауту получаем внятную ошибку и освобождаем UI.
const DEFAULT_TIMEOUT_MS = 15000;
// Старт/стоп бота — на сервере это spawn Python-процесса (проверка зависимостей
// кэшируется, но первый запуск может занять пару секунд), поэтому запас больше.
export const ACTION_TIMEOUT_MS = 30000;

type FetchOptions = RequestInit & { timeoutMs?: number };

async function apiFetch(url: string, options: FetchOptions = {}) {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, ...init } = options;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(url, { ...init, signal: ctrl.signal });
    if (!r.ok) {
      const text = await r.text().catch(() => "Unknown error");
      throw new Error(`API ${r.status}: ${text}`);
    }
    return await r.json();
  } catch (e) {
    if ((e as { name?: string } | null)?.name === "AbortError") {
      throw new Error(`API не ответил за ${Math.round(timeoutMs / 1000)} с (таймаут)`);
    }
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

export async function fetchBots() {
  return apiFetch(`${API}/bots`);
}

/** Один бот по символу (с распарсенной позицией) — для опроса активной ноги. */
export async function fetchBot(symbol: string) {
  return apiFetch(`${API}/bots/${encodeURIComponent(symbol.toUpperCase())}`);
}

/** Текущая mark-цена символа с Binance (через кэш API). */
export async function fetchTickerPrice(
  symbol: string,
): Promise<{ symbol: string; price: number | string; source?: string }> {
  return apiFetch(`${API}/ticker/price/${encodeURIComponent(symbol.toUpperCase())}`, { timeoutMs: 10000 });
}

// Глобальный режим флота: "semi_auto" (полуавтоматический — обычные входы
// бота по сигналам), "manual" (ручной — только явные одноразовые заявки из
// диалога) или "auto" (тренд-оркестратор). Локальный для каждого API
// (LIVE и TESTNET — разные контейнеры и разные файлы состояния).
export type FleetMode = "semi_auto" | "manual" | "auto";

export interface AutoModeState {
  mode: FleetMode;
  schema_version?: number;
  updated_at: string;
  last_tick_at?: string | null;
  last_action?: string | null;
  env?: string;
}

export async function fetchAutoMode(): Promise<AutoModeState> {
  return apiFetch(`${API}/mode`);
}

export async function setAutoMode(mode: FleetMode): Promise<AutoModeState> {
  return apiFetch(`${API}/mode`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
    timeoutMs: ACTION_TIMEOUT_MS,
  });
}

/**
 * Рыночные свечи для диалога ручной сделки: Binance Futures klines +
 * Bollinger(20,2), EMA20/50, объём и ADX (сила тренда 0..100) на сервере.
 */
export type MarketTimeframe = "5m" | "15m" | "1h" | "4h" | "1d";

export interface MarketCandle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  bb_upper: number | null;
  bb_middle: number | null;
  bb_lower: number | null;
  ema20: number | null;
  ema50: number | null;
}

export interface MarketCandlesResponse {
  symbol: string;
  timeframe: MarketTimeframe;
  candles: MarketCandle[];
  indicators: {
    adx: number | null;
    trend_strength: number | null;
    bb_period: number;
    bb_stddev: number;
    last_close: number | null;
    last_bb_upper: number | null;
    last_bb_middle: number | null;
    last_bb_lower: number | null;
    last_ema20: number | null;
    last_ema50: number | null;
  };
  updated_at: string;
}

export async function fetchMarketCandles(
  symbol: string,
  timeframe: MarketTimeframe,
): Promise<MarketCandlesResponse> {
  const qs = new URLSearchParams({ symbol, timeframe });
  return apiFetch(`${API}/market/candles?${qs.toString()}`, { timeoutMs: ACTION_TIMEOUT_MS });
}

/** Одноразовая ручная заявка (очередь для бота, только в режиме manual). */
export type ManualOrderSide = "LONG" | "SHORT";
export type ManualOrderType = "market" | "limit";
export type ManualOrderStatus = "pending" | "claimed" | "done" | "failed" | "cancelled";

export type ManualInvalidationType =
  | "close_below"
  | "close_above"
  | "price_below"
  | "price_above";

/** Условие отмены лимитного ордера до исполнения (от Claude). */
export interface ManualInvalidationCondition {
  type: ManualInvalidationType;
  /** Таймфрейм закрытия свечи для close_*; для price_* — null. */
  timeframe: string | null;
  price: number;
}

export interface ManualOrder {
  id: number;
  symbol: string;
  side: ManualOrderSide;
  volume_usd: number;
  sl_pct: number;
  tp_pct: number;
  order_type?: ManualOrderType;
  limit_price?: number | null;
  cancel_requested?: boolean;
  status: ManualOrderStatus;
  note?: string | null;
  result?: Record<string, unknown> | null;
  created_at: string;
  claimed_at?: string | null;
  processed_at?: string | null;
  // Время автоматической отмены по TTL (индивидуальный ttl_sec заявки или
  // env MANUAL_ORDER_TTL_SEC / MANUAL_LIMIT_TTL_SEC; 0/null — TTL выключен).
  ttl_sec?: number | null;
  cancel_at?: string | null;
  limit_ttl_sec?: number | null;
  limit_cancel_at?: string | null;
  /** Текстовое условие отмены от Claude (для отображения). */
  invalidation?: string | null;
  /** Структурированные условия отмены, которые проверяет бот. */
  invalidation_conditions?: ManualInvalidationCondition[] | null;
}

export interface CreateManualOrderPayload {
  symbol: string;
  side: ManualOrderSide;
  volume_usd: number;
  sl_pct: number;
  tp_pct: number;
  order_type?: ManualOrderType;
  limit_price?: number;
  /** Индивидуальный TTL отмены лимита (сек); не задан — глобальный env. */
  ttl_sec?: number;
  invalidation?: string;
  invalidation_conditions?: ManualInvalidationCondition[];
}

export async function createManualOrder(
  payload: CreateManualOrderPayload,
): Promise<{ ok: boolean; order: ManualOrder }> {
  return apiFetch(`${API}/manual-orders`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: ACTION_TIMEOUT_MS,
  });
}

export async function fetchManualOrder(id: number): Promise<{ ok: boolean; order: ManualOrder }> {
  return apiFetch(`${API}/manual-orders/${id}`);
}

export async function cancelManualOrder(
  id: number,
): Promise<{ ok: boolean; order: ManualOrder; cancelling?: boolean }> {
  return apiFetch(`${API}/manual-orders/${id}/cancel`, {
    method: "POST",
    timeoutMs: ACTION_TIMEOUT_MS,
  });
}

export async function fetchManualOrders(
  symbol?: string,
  limit = 20,
): Promise<{ ok: boolean; orders: ManualOrder[] }> {
  const qs = new URLSearchParams();
  if (symbol) qs.set("symbol", symbol);
  qs.set("limit", String(limit));
  return apiFetch(`${API}/manual-orders?${qs.toString()}`);
}

export type ManualAiProvider = "gemini" | "openrouter" | "groq";

export interface AnalyzeManualOrderAiPayload {
  prompt: string;
  image_data_url: string;
  provider?: ManualAiProvider;
  /** Ключ провайдера; пусто — сервер возьмёт ключ из env. */
  api_key?: string;
  model?: string;
}

export interface AnalyzeManualOrderAiResponse {
  ok: boolean;
  provider: ManualAiProvider;
  model: string;
  text: string;
}

/**
 * Автоматический AI-разбор графика через бесплатного vision-провайдера
 * (Gemini / OpenRouter / Groq). Возвращает текст ответа модели; заявку
 * не создаёт — форму заполняет и отправляет пользователь.
 */
export async function analyzeManualOrderAi(
  payload: AnalyzeManualOrderAiPayload,
): Promise<AnalyzeManualOrderAiResponse> {
  return apiFetch(`${API}/manual-orders/ai-analyze`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 90000,
  });
}

/**
 * Рекомендательные рыночные индикаторы (ATR14%, EMA20) по klines Binance.
 * Считаются на API-сервере и кэшируются; торговую логику не меняют.
 */
export type AtrRegime = "LOW" | "MID" | "HIGH";
export type EmaTrend = "up" | "down" | "flat";

export interface MarketIndicator {
  symbol: string;
  timeframe: string;
  price: number | null;
  atr: number | null;
  atr_pct: number | null;
  atr_avg_pct: number | null;
  atr_percentile: number | null;
  atr_regime: AtrRegime | null;
  ema20: number | null;
  ema_dev_pct: number | null;
  ema_slope_pct: number | null;
  ema_trend: EmaTrend | null;
  move_pct: number | null;
  move_atr: number | null;
  move_efficiency: number | null;
  recommendation_score: number | null;
  bars: number;
  updated_at: string;
  error?: string | null;
}

export async function fetchIndicators(
  symbols: string[],
  timeframe = "5m"
): Promise<{ timeframe: string; indicators: MarketIndicator[] }> {
  const qs = new URLSearchParams();
  if (symbols.length) qs.set("symbols", symbols.join(","));
  qs.set("timeframe", timeframe);
  return apiFetch(`${API}/indicators?${qs.toString()}`, { timeoutMs: ACTION_TIMEOUT_MS });
}

/**
 * Trend-модуль (services/trend): внутридневной тренд 4h + ранние 1h/15m и
 * вероятность разворота. API читает готовый снимок trend_<env>.json.
 */
export interface TrendDecision {
  symbol: string;
  time: string;
  trend: string;
  trend_score: number;
  trend_strength: number;
  reversal_probability: number;
  reversal_direction: string;
  preliminary: boolean;
  signals: string[];
  recommendation: string;
  meta?: Record<string, unknown>;
}

export interface TrendSymbolView extends TrendDecision {
  early?: TrendDecision | null;
}

export interface TrendAutoModeConfig {
  start_score: number;
  start_min_strength: number;
  start_max_reversal: number;
  stop_score: number;
  stop_max_reversal: number;
  allowed_trends: string[];
  allowed_recommendations: string[];
}

export interface TrendResponse {
  env: string;
  available: boolean;
  usable: boolean;
  stale: boolean;
  age_sec: number | null;
  max_age_sec: number;
  status: string | null;
  error: string | null;
  unavailable_reason: string | null;
  updated_at: string | null;
  started_at: string | null;
  preliminary_mode?: string;
  timeframes?: { main?: string; early?: string[]; recompute?: string };
  universe: string[];
  universe_source?: string | null;
  universe_error?: string | null;
  warming_symbols: string[];
  errors: Record<string, Record<string, string>>;
  global_errors: Record<string, string>;
  auto_mode: TrendAutoModeConfig;
  config?: Record<string, unknown>;
  stats?: Record<string, unknown>;
  symbols: Record<string, TrendSymbolView>;
}

export async function fetchTrend(): Promise<TrendResponse> {
  return apiFetch(`${API}/trend`);
}

export async function fetchTrades(symbol?: string, limit = 50) {
  // Собираем query через URLSearchParams, а не через `new URL(...)`: API теперь
  // относительный ("/api"), а `new URL` без базового URL бросает TypeError.
  // Раньше ошибка глушилась в Promise.allSettled, и вкладка Trades оставалась
  // пустой при вполне рабочем API.
  const qs = new URLSearchParams();
  if (symbol) qs.set("symbol", symbol);
  qs.set("limit", String(limit));
  return apiFetch(`${API}/trades?${qs.toString()}`);
}

export async function fetchStats() {
  return apiFetch(`${API}/trades/stats`);
}

export async function startBot(symbol: string) {
  return apiFetch(`${API}/bots/${symbol}/start`, { method: "POST", timeoutMs: ACTION_TIMEOUT_MS });
}

export async function stopBot(symbol: string) {
  return apiFetch(`${API}/bots/${symbol}/stop`, { method: "POST", timeoutMs: ACTION_TIMEOUT_MS });
}

// Жёсткое убийство процесса (экстренная остановка). Позиции на бирже остаются.
export async function killBot(symbol: string) {
  return apiFetch(`${API}/bots/${symbol}/kill`, { method: "POST", timeoutMs: ACTION_TIMEOUT_MS });
}

export async function deleteBot(symbol: string) {
  return apiFetch(`${API}/bots/${symbol}`, { method: "DELETE" });
}

export async function updateConfig(symbol: string, config: Record<string, unknown>) {
  return apiFetch(`${API}/bots/${symbol}/config`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config),
  });
}

// Глобальный лимит ног реверс-цепочки для ВСЕХ ботов (без перезапуска).
export async function fetchGlobalMaxChainLegs(): Promise<{ max_chain_legs: number | null }> {
  return apiFetch(`${API}/bots/config/global/max_chain_legs`);
}

export async function updateGlobalMaxChainLegs(max_chain_legs: number | null) {
  return apiFetch(`${API}/bots/config/global/max_chain_legs`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ max_chain_legs }),
  });
}

export async function runBacktest(symbol: string, payload: Record<string, unknown>) {
  return apiFetch(`${API}/backtest/${symbol}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function syncBinance(): Promise<{ success: boolean; synced: number }> {
  return apiFetch(`${API}/binance-sync`, { method: "POST" });
}

export async function clearTrades(): Promise<{ deleted: number }> {
  return apiFetch(`${API}/trades`, { method: "DELETE" });
}

export async function getRecoveryConfig(): Promise<{ recovery_enabled: boolean; recovery_bonus_pct: number; recovery_max_pct: number }> {
  return apiFetch(`${API}/recovery/config`);
}

export async function syncClosedTrades(): Promise<{ synced: number; total: number }> {
  return apiFetch(`${API}/trades/sync-closed`, { method: "POST" });
}

export async function updateRecoveryConfig(config: { recovery_enabled: boolean; recovery_bonus_pct: number; recovery_max_pct: number }): Promise<{ recovery_enabled: boolean; recovery_bonus_pct: number; recovery_max_pct: number }> {
  return apiFetch(`${API}/recovery/config`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config),
  });
}

export async function healthz(): Promise<boolean> {
  try {
    const r = await fetch(`${API}/healthz`, { method: "GET" });
    return r.ok;
  } catch {
    return false;
  }
}

export async function refreshBots(): Promise<{ success: boolean; message: string }> {
  return apiFetch(`${API}/refresh`, { method: "POST" });
}

export async function stopAllBots(): Promise<{ success: boolean; message: string; bots: { symbol: string; is_running: boolean }[] }> {
  return apiFetch(`${API}/bots/stop-all`, { method: "POST" });
}

export async function closeAllAndReset(): Promise<{ success: boolean; closed_trades: number; message: string }> {
  return apiFetch(`${API}/trading/close-and-reset`, { method: "POST" });
}

export async function clearRecoveryChains(): Promise<{ deleted: number }> {
  return apiFetch(`${API}/recovery/chains`, { method: "DELETE" });
}

export async function armBot(symbol: string) {
  return apiFetch(`${API}/bots/${symbol}/arm`, { method: "POST" });
}

export async function disarmBot(symbol: string) {
  return apiFetch(`${API}/bots/${symbol}/disarm`, { method: "POST" });
}

export async function closeAllLive() {
  return apiFetch(`${API}/live/close-all`, { method: "POST" });
}

export async function fetchDailyLoss(): Promise<{
  bot_env: string;
  day?: string;
  limit: number;
  limit_pct?: number;
  limit_source?: string;
  net: number;
  realized?: number;
  unrealized?: number;
  baseline?: number;
  baseline_source?: string;
  remaining_usd?: number;
  degraded?: boolean;
  tripped: boolean;
}> {
  return apiFetch(`${API}/live/daily-loss`);
}

export async function fetchDrawdown(): Promise<{
  bot_env: string;
  wallet: number;
  upnl: number;
  equity: number;
  reference: number;
  threshold_pct: number;
  default_threshold_pct: number;
  enabled: boolean;
  drawdown_pct: number;
  worst_symbol: string | null;
  positions: Array<{ symbol: string; upnl: number; loss_pct: number; threshold_pct: number }>;
}> {
  return apiFetch(`${API}/live/drawdown`);
}

/** Точное число открытых сделок (не зависит от limit/offset страницы trades). */
export async function fetchOpenTradesCount(): Promise<{ count: number }> {
  return apiFetch(`${API}/trades/count-open`);
}

export interface TradeLegView {
  id: number;
  trade_id: number;
  leg_index: number;
  direction: string;
  entry_price: number;
  exit_price: number | null;
  qty: number;
  pnl: number | null;
  exit_reason: string | null;
  entry_time: string;
  exit_time: string | null;
  is_open: boolean;
  sl_price: number | null;
  tp1_price: number | null;
}

export interface PositionView {
  id: number;
  symbol: string;
  direction: string;
  entry_price: number;
  qty: number;
  pnl: number | null;
  is_open: boolean;
  status: string;
  exit_reason: string | null;
  entry_time: string;
  exit_time: string | null;
  cycle_pnl: number | null;
  chain_depth: number | null;
  /** "manual" = позиция открыта ручным ордером. */
  preset?: string | null;
  is_manual?: boolean;
  legs: TradeLegView[];
}

/** История позиций с ногами (для админки и кабинета клиента). */
export async function fetchPositions(params: { clientId?: number; symbol?: string; limit?: number } = {}): Promise<{ positions: PositionView[] }> {
  const qs = new URLSearchParams();
  if (params.clientId) qs.set("clientId", String(params.clientId));
  if (params.symbol) qs.set("symbol", params.symbol);
  if (params.limit) qs.set("limit", String(params.limit));
  return apiFetch(`${API}/trades/positions?${qs.toString()}`);
}

// Релей testnet→live: счётчики и последний сигнал.
export async function fetchRelayStats(symbol?: string): Promise<{
  symbol: string | null; pending: number; consumed: number; skipped: number;
  last: any | null; last_consumed: any | null;
}> {
  const url = symbol ? `${API}/signals/stats?symbol=${symbol}` : `${API}/signals/stats`;
  return apiFetch(url);
}

// Тумблер relay-only: пишем в БД (YAML это поле не использует).
export async function setRelayOnly(symbol: string, value: boolean): Promise<unknown> {
  return updateConfig(symbol, { relay_only: value });
}

// Глобальный статус торговли: max_positions, max_positions_with_expired, и др.
export async function fetchTradingStatus(): Promise<{
  max_positions: number;
  max_positions_with_expired: number;
  max_position_loss_pct: number;
}> {
  return apiFetch(`${API}/trading/status`);
}

// ── Внутренний счёт (комиссия платформы 10% с прибыли) ──────────────────────

export interface InternalAccount {
  id: number;
  user_id: number;
  client_id?: number;
  balance_usd: number;
  cum_pnl_usd?: number;
  hwm_pnl_usd?: number;
  high_water_mark_usd: number; // совместимость: дубль hwm_pnl_usd
  created_at: string;
  updated_at: string;
}

export interface InternalTransaction {
  id: number;
  client_id?: number;
  type: "gift" | "topup" | "fee" | "adjustment" | "refund" | string;
  amount_usd: number;
  balance_after_usd: number;
  cum_pnl_after_usd?: number | null;
  related_trade_id: number | null;
  reason?: string | null;
  created_at: string;
}

export interface InternalMe {
  account: InternalAccount;
  transactions: InternalTransaction[];
}

export async function internalMe(): Promise<InternalMe> {
  return apiFetch(`${API}/internal-account/me`);
}

export async function internalStatement(limit = 200) {
  return apiFetch(`${API}/internal-account/statement?limit=${limit}`);
}

export interface BillingClient {
  id: number;
  email: string;
  status: string;
  role: string;
  balance_usd: number;
}

export async function internalClients(): Promise<{ clients: BillingClient[] }> {
  return apiFetch(`${API}/internal-account/clients`);
}

export interface ClientKeyInfo {
  id: number;
  mask: string;
  label: string | null;
  ipWhitelisted: boolean | null;
  status: string;
  updatedAt: string;
}

export interface ClientDetail {
  client: { id: number; email: string; status: string; role: string };
  key: ClientKeyInfo | null;
  masterKeyReady: boolean;
  account: {
    id: number;
    user_id: number;
    client_id: number;
    balance_usd: number;
    cum_pnl_usd: number;
    hwm_pnl_usd: number;
    high_water_mark_usd: number;
    created_at: string;
    updated_at: string;
  };
  transactions: InternalTransaction[];
}

export async function internalClientDetail(clientId: number): Promise<ClientDetail> {
  return apiFetch(`${API}/internal-account/clients/${clientId}`);
}

/** Сохранить ключи Binance клиента (секрет шифруется на сервере). */
export async function internalSaveKeys(
  clientId: number,
  apiKey: string,
  apiSecret: string,
  label?: string,
  ipWhitelisted?: boolean,
): Promise<{ ok: boolean; id: number; mask: string; created: boolean }> {
  return apiFetch(`${API}/internal-account/clients/${clientId}/keys`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ apiKey, apiSecret, label, ipWhitelisted }),
  });
}

export async function internalDeleteKeys(clientId: number): Promise<{ ok: boolean; deleted: boolean }> {
  return apiFetch(`${API}/internal-account/clients/${clientId}/keys`, { method: "DELETE" });
}

/** Установить точный баланс клиента (админ-токен добавляет vite-прокси). */
export async function internalSetBalance(clientId: number, balanceUsd: number, reason?: string): Promise<{
  ok: boolean;
  clientId: number;
  balanceBeforeUsd: number;
  balanceAfterUsd: number;
  deltaUsd: number;
  unchanged: boolean;
}> {
  return apiFetch(`${API}/internal-account/clients/${clientId}/balance`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ balanceUsd, reason: reason || undefined }),
  });
}

/** Ручное пополнение внутреннего счёта (админ-токен добавляет vite-прокси). */
export async function internalTopUp(amountUsd: number, reason?: string, clientId?: number): Promise<{
  ok: boolean;
  clientId: number;
  amountUsd: number;
  balanceBeforeUsd: number;
  balanceAfterUsd: number;
  alreadyApplied: boolean;
}> {
  return apiFetch(`${API}/internal-account/topup`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ amountUsd, reason: reason || undefined, clientId }),
  });
}

// ── Регистрация пользователей через Telegram ────────────────────────────────
// Отдельный сервис (127.0.0.1:5100). Через домен путь /bot-api идёт в Caddy →
// сервис регистрации; при прямом доступе к vite работает прокси из vite.config.
const REG_API = "/bot-api/registration";

export interface RegisteredUser {
  id: number;
  email: string;
  role: string;
  status: "active" | "pending" | "blocked" | string;
  source: string;
  telegram_id: number | null;
  telegram_username: string | null;
  first_name: string | null;
  last_name: string | null;
  photo_url: string | null;
  notes: string | null;
  client_id: number | null;
  created_at: string;
  updated_at: string;
  last_login_at: string | null;
  balance_usd: number;
  hwm_usd: number;
  bots_count: number;
  consent_messages: boolean;
  consent_at: string | null;
  profile_slug: string;
  profile_url: string;
}

export interface RegistrationStats {
  total: number;
  telegram: number;
  active: number;
  blocked: number;
  registered_today: number;
  total_balance_usd: number;
}

export async function registrationUsers(limit = 500): Promise<{ users: RegisteredUser[] }> {
  return apiFetch(`${REG_API}/users?limit=${limit}`);
}

export async function registrationStats(): Promise<RegistrationStats> {
  return apiFetch(`${REG_API}/stats`);
}

export async function registrationSetStatus(id: number, status: "active" | "blocked") {
  return apiFetch(`${REG_API}/users/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
}

/** Удалить зарегистрированного пользователя (вместе с его счётом). */
export async function registrationDeleteUser(id: number): Promise<{
  ok: boolean;
  deleted: boolean;
  user_id: number;
  client_id: number | null;
}> {
  return apiFetch(`${REG_API}/users/${id}`, { method: "DELETE" });
}

export async function registrationSettings(): Promise<{ default_gift_usd: number }> {
  return apiFetch(`${REG_API}/settings`);
}

export async function registrationSetGift(default_gift_usd: number): Promise<{
  ok: boolean;
  default_gift_usd: number;
}> {
  return apiFetch(`${REG_API}/settings`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ default_gift_usd }),
  });
}

// Обновление глобальных лимитов позиций (max_position_loss_pct — убыток всей
// позиции в % от депозита; один порог на всех ботов)
export async function updateGlobalLimits(
  max_positions: number,
  max_positions_with_expired: number,
  max_position_loss_pct?: number,
): Promise<{
  success: boolean;
  max_positions: number;
  max_positions_with_expired: number;
  max_position_loss_pct: number;
}> {
  return apiFetch(`${API}/trading/global-limits`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ max_positions, max_positions_with_expired, max_position_loss_pct }),
  });
}

// ── Добавление объёма к открытой позиции (README §26) ────────────────────────
// Отдельный сервис на 127.0.0.1:5200, наружу отдаётся Caddy по /scale-api/*.
// Он лишь передаёт команду процессу бота через файл и ждёт ответ: уровни
// (SL/TP/объём) живут в памяти бота, поэтому исполняет их сам бот.
const SCALE_API = (import.meta.env.VITE_SCALE_URL as string | undefined) || "/scale-api";

export interface ScaleLevelView {
  direction?: string;
  is_reverse?: boolean;
  chain_step?: number;
  qty?: number;
  entry?: number;
  mark?: number;
  sl?: number;
  sl_backstop?: number | null;
  tp?: number;
  risk_usd?: number | null;
  leg_loss_usd?: number | null;
  position_loss_usd?: number | null;
  upnl?: number;
  cycle_pnl?: number;
  wallet?: number;
  cap_pct?: number;
  cap_usd?: number;
  cap_left_usd?: number;
  sl_dist_pct?: number | null;
  tp_dist_pct?: number | null;
  cap_dist_pct?: number | null;
  notional_usd?: number;
}

export interface ScalePlanView {
  add_usdt?: number;
  add_qty?: number;
  reduce_usdt?: number;
  reduce_qty?: number;
  fill_price_est?: number;
  margin_usd?: number;
  new_qty?: number;
  new_entry?: number;
  new_sl?: number;
  new_sl_backstop?: number;
  new_tp?: number;
  new_risk_usd?: number;
  new_leg_loss_usd?: number;
  new_position_loss_usd?: number;
  new_sl_dist_pct?: number | null;
  new_tp_dist_pct?: number | null;
  new_cap_dist_pct?: number | null;
  new_notional_usd?: number;
}

export interface ScaleAfterView {
  qty?: number;
  entry?: number;
  mark?: number;
  sl?: number;
  sl_backstop?: number;
  tp?: number;
  risk_usd?: number;
  leg_loss_usd?: number;
  position_loss_usd?: number;
  filled_qty?: number;
  vwap?: number;
  chunks?: number;
  tp_placed?: boolean;
  backstop_algo_id?: number | null;
  sl_dist_pct?: number | null;
  tp_dist_pct?: number | null;
}

export interface ScaleResult {
  id?: string;
  symbol?: string;
  action?: string;
  ok: boolean;
  error?: string | null;
  before?: ScaleLevelView;
  plan?: ScalePlanView;
  after?: ScaleAfterView;
  warnings?: string[];
}

async function scaleRequest(
  action: "preview" | "execute" | "reduce_preview" | "reduce_execute",
  symbol: string,
  addUsdt: number,
  reduceUsdt: number,
): Promise<ScaleResult> {
  return apiFetch(`${SCALE_API}/${action}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      symbol,
      add_usdt: addUsdt,
      reduce_usdt: reduceUsdt,
    }),
    // preview — быстрый расчёт; execute включает MARKET-ордер и постановку TP/SL.
    timeoutMs: action === "preview" || action === "reduce_preview" ? 35000 : 130000,
  });
}

export function scalePreview(symbol: string, addUsdt: number): Promise<ScaleResult> {
  return scaleRequest("preview", symbol, addUsdt, 0);
}

export function scaleExecute(symbol: string, addUsdt: number): Promise<ScaleResult> {
  return scaleRequest("execute", symbol, addUsdt, 0);
}

export function scaleReducePreview(symbol: string, reduceUsdt: number): Promise<ScaleResult> {
  // /scale-api принимает только /preview и /execute; action=reduce_preview
  // сервис выбирает сам по полю reduce_usdt. Отдельных путей нет.
  return scaleRequest("preview", symbol, 0, reduceUsdt);
}

export function scaleReduceExecute(symbol: string, reduceUsdt: number): Promise<ScaleResult> {
  // Аналогично: /execute + reduce_usdt → action=reduce_execute на стороне бота.
  return scaleRequest("execute", symbol, 0, reduceUsdt);
}
