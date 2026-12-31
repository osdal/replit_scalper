import { useState, useEffect, useCallback, useMemo, Fragment } from "react";
import OptimizerTab from "./OptimizerTab";
import RecoveryTab from "./RecoveryTab";
import RecommendationsTab from "./RecommendationsTab";
import ManualTradeDialog from "./ManualTradeDialog";
import TrendTab from "./TrendTab";
import LivePanel from "./LivePanel";
import OpsControl from "./OpsControl";
import { fmtKyiv, fmtKyivTime } from "./lib/kyivTime";
import { formatManualInvalidationConditions, manualOrderCancelDeadline, manualOrderCancelPrice, normalizeManualInvalidationConditions } from "./lib/manualOrders";
import { fetchBots, fetchTrades, fetchStats, fetchDrawdown, fetchOpenTradesCount, startBot, stopBot, killBot, deleteBot, syncBinance, runBacktest, clearTrades, refreshBots, stopAllBots, clearRecoveryChains, healthz, updateConfig, closeAllAndReset, internalMe, internalStatement, internalTopUp, registrationUsers, registrationStats, registrationSetStatus, registrationDeleteUser, registrationSettings, registrationSetGift, internalClientDetail, internalSetBalance, internalSaveKeys, internalDeleteKeys, fetchPositions, fetchIndicators, type PositionView, type ClientDetail, type RegisteredUser, type RegistrationStats, type MarketIndicator, scalePreview, scaleExecute, scaleReducePreview, scaleReduceExecute, type ScaleResult, fetchAutoMode, setAutoMode, type AutoModeState, type FleetMode, fetchManualOrders, cancelManualOrder, type ManualOrder } from "./hooks/useApi";
import { Card, CardContent, CardHeader, CardTitle } from "./components/ui/card";
import { Badge } from "./components/ui/badge";
import { Button } from "./components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "./components/ui/tabs";
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from "./components/ui/table";
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine,
} from "recharts";
import {
  Activity, TrendingUp, TrendingDown, DollarSign, BarChart2, AlertTriangle, Zap,
  Play, Square, RefreshCw, Settings, Link2, Download, History, Trash2, Wallet, Coins, Layers,
  User, Users, ShieldCheck, Ban, CheckCircle2, KeyRound, Sparkles, Hand,
} from "lucide-react";

// ── Types ────────────────────────────────────────────────────────────────────

interface Position {
  direction: "LONG" | "SHORT";
  entry_price: number;
  sl_price: number;
  tp1_price: number;
  tp2_price: number;
  total_qty: number;
  remaining_qty: number;
  tp1_hit: boolean;
  realized_pnl: number;
}

interface Bot {
  symbol: string;
  mode: string;
  is_running: boolean;
  last_heartbeat: string | null;
  current_price: number | null;
  position: Position | null;
  leverage: number;
  risk_pct: number;
  sl_pct: number;
  tp1_pct: number;
  tp2_pct: number;
  timeframe: string;
  llm_status?: LLMStatus | null;
  stop_reason?: string | null;
  stop_requested?: boolean;
  max_position_notional_usd?: number;
  max_position_pct_equity?: number;
  position_size_usd?: number;
  trade_mode?: string;
  chain_mode?: string;
  expired_after_minutes?: number;
  max_positions?: number;
  max_positions_with_expired?: number;
  slot_release_minutes?: number;
  position_loss_pct?: number;
  total_loss_pct?: number;
  paper_balance?: number;
  position_size_pct?: number;
}

// Причины самоостановки бота (пишет сам бот, API сбрасывает при следующем старте).
const STOP_REASON_LABELS: Record<string, string> = {
  watchdog_no_candles: "самостоп: нет свечей",
  process_exited: "процесс завершился",
  graceful_stop: "мягкая остановка (Stop)",
  graceful_stop_timeout: "мягкая остановка: таймаут",
};

interface LLMProviderStatus {
  name: string;
  state: string;          // idle | ok | degraded | blocked | error
  last_error: string;
  errors_since_ok: number;
}

interface LLMStatus {
  enabled: boolean;
  last_result: string;    // idle | approved | rejected | skipped | all_failed
  last_error: string;
  providers?: Record<string, LLMProviderStatus> | null;
}

interface Trade {
  id: number;
  symbol: string;
  direction: string;
  entry_price: number;
  exit_price: number | null;
  qty: number;
  sl_price?: number | null;
  tp1_price?: number | null;
  tp2_price?: number | null;
  pnl: number | null;
  exit_reason: string | null;
  entry_time: string;
  exit_time: string | null;
  is_open: boolean;
  mode: string;
  /** Пресет сигнала; "manual" = позиция открыта ручным ордером. */
  preset?: string | null;
  commission?: number | null;
  status?: string;
  reject_reason?: string | null;
  leg_pnl?: number | null;
  cycle_pnl?: number | null;
  chain_depth?: number | null;
  cycle_close_reason?: string | null;
}

interface Stats {
  symbol: string;
  total: number;
  wins: number;
  losses: number;
  win_rate: number;
  total_pnl: number;
  avg_win: number;
  avg_loss: number;
}

// Сводка по счёту для верхних карточек: баланс/открытый PnL приходят с биржи
// через /api/live/drawdown, маржа считается по открытым позициям ботов.
interface AccountSnapshot {
  wallet: number;
  upnl: number;
  margin: number;
  open_trades: number;
}

// Внутренний счёт (комиссия платформы 10% с прибыли)
interface InternalAccount {
  id: number;
  user_id: number;
  client_id?: number;
  balance_usd: number;
  cum_pnl_usd?: number;
  hwm_pnl_usd?: number;
  high_water_mark_usd: number;
  created_at: string;
  updated_at: string;
}

interface InternalTransaction {
  id: number;
  type: string;
  amount_usd: number;
  balance_after_usd: number;
  cum_pnl_after_usd?: number | null;
  related_trade_id: number | null;
  reason?: string | null;
  created_at: string;
}

interface BacktestParams {
  symbol: string;
  ema_fast: number;
  ema_slow: number;
  sl_pct: number;
  tp1_pct: number;
  tp2_pct: number;
  volume_multiplier: number;
  tp1_close_pct: number;
  risk_pct: number;
  htf_enabled: boolean;
  htf_ema_fast: number;
  htf_ema_slow: number;
  start: string;
  end: string;
}

interface BacktestResult {
  total_trades: number;
  wins: number;
  losses: number;
  win_rate: number;
  total_pnl: number;
  avg_win: number;
  avg_loss: number;
  max_drawdown: number;
  initial_balance: number;
  final_balance: number;
  return_pct: number;
}

interface BotConfig {
  timeframe: string;
  leverage: number;
  risk_pct: number;
  sl_pct: number;
  tp1_pct: number;
  tp1_close_pct: number;
  tp2_pct: number;
  ema_fast: number;
  ema_slow: number;
  volume_ma_period: number;
  volume_multiplier: number;
  htf_enabled: boolean;
  htf_timeframe: string;
  htf_ema_fast: number;
  htf_ema_slow: number;
  auto_mode: boolean;
  paper_balance: number;
}

// ── Helpers ──────────────────────────────────────────────────────────────────

function fmt(n: number | null | undefined, decimals = 2) {
  if (n == null) return "—";
  return n.toFixed(decimals);
}

// Цены бывают и $0.000012, и $60000 — toFixed(4) для мелких монет бесполезен.
// Показываем знаков столько, сколько нужно, чтобы цифры были различимы.
function fmtPrice(n: number | null | undefined) {
  if (n == null || !Number.isFinite(n)) return "—";
  if (n === 0) return "0";
  const abs = Math.abs(n);
  if (abs >= 1000) return n.toFixed(2);
  if (abs >= 1) return n.toFixed(4);
  if (abs >= 0.01) return n.toFixed(5);
  return n.toPrecision(6);
}

// ── Лимитные ручные ордера: колонка «Отмена» ──────────────────────────────

// Текст для колонки «Отмена» строки списка ручных ордеров.
// Для открытых (pending/claimed) лимитных ордеров показываем условие
// отмены по цене и время отмены по TTL (если TTL задан).
function manualOrderCancelCell(o: ManualOrder): string {
  if (o.order_type !== "limit") return "—";
  const cp = manualOrderCancelPrice(o);
  if (cp == null) return "—";
  if (o.status !== "pending" && o.status !== "claimed") return "—";
  const cond = o.side === "LONG" ? "≤" : "≥";
  let s = `${cond} $${fmtPrice(cp)}`;
  const dl = manualOrderCancelDeadline(o);
  if (dl != null) s += ` · отмена ${fmtKyiv(dl)}`;
  const conds = normalizeManualInvalidationConditions(o.invalidation_conditions);
  if (conds.length > 0) s += ` · ${formatManualInvalidationConditions(conds)}`;
  return s;
}

function fmtTime(iso: string | null) {
  return fmtKyiv(iso);
}

function heartbeatAge(ts: string | null): string {
  if (!ts) return "never";
  const sec = Math.floor((Date.now() - new Date(ts).getTime()) / 1000);
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  return `${Math.floor(sec / 3600)}h ago`;
}

function llmProviderBadges(status: LLMStatus) {
  if (!status.enabled) return <span className="px-2 py-0.5 rounded-full bg-zinc-800 text-zinc-500 text-xs">off</span>;
  const providers = status.providers ? Object.values(status.providers) : [];
  const colorFor = (state: string) => {
    if (state === "ok") return "bg-emerald-500/15 text-emerald-300 border-emerald-500/40";
    if (state === "degraded") return "bg-yellow-500/15 text-yellow-300 border-yellow-500/40";
    if (state === "blocked") return "bg-red-500/15 text-red-300 border-red-500/40";
    if (state === "error") return "bg-red-500/15 text-red-300 border-red-500/40";
    return "bg-zinc-800 text-zinc-400 border-zinc-700";
  };
  return (
    <>
      {providers.map((p) => (
        <span
          key={p.name}
          title={p.last_error || p.state}
          className={`px-2 py-0.5 rounded-full border text-xs ${colorFor(p.state)}`}
        >
          {p.name}:{p.state}
        </span>
      ))}
      {providers.length === 0 && (
        <span className="px-2 py-0.5 rounded-full bg-zinc-800 text-zinc-500 text-xs">no providers</span>
      )}
      {status.last_result && status.last_result !== "idle" && (
        <span
          className={`px-2 py-0.5 rounded-full border text-xs ${
            status.last_result === "rate_limited"
              ? "bg-yellow-500/15 text-yellow-300 border-yellow-500/40"
              : "bg-zinc-800 text-zinc-400 border-zinc-700"
          }`}
        >
          last: {status.last_result}
        </span>
      )}
    </>
  );
}

// ── Bot Card ─────────────────────────────────────────────────────────────────

function BotCard({ bot, onToggle, onKill, onSaveConfig, isToggling, onDelete, trades, indicator, onOpenManual }: { bot: Bot; onToggle: () => void; onKill: () => void; onSaveConfig: (symbol: string, cfg: Record<string, unknown>) => void; isToggling: boolean; onDelete: (symbol: string) => void; trades: Trade[]; indicator?: MarketIndicator | null; onOpenManual?: (symbol: string) => void }) {
  const [showCfg, setShowCfg] = useState(false);
  const [cfg, setCfg] = useState<Record<string, string>>({});

  const openCfg = () => {
    setCfg({
      leverage: String(bot.leverage ?? ""),
      risk_pct: String(bot.risk_pct ?? ""),
      sl_pct: String(bot.sl_pct ?? ""),
      tp1_pct: String(bot.tp1_pct ?? ""),
      position_size_usd: String(bot.position_size_usd ?? 0),
      trade_mode: String(bot.trade_mode ?? "manual"),
      chain_mode: String(bot.chain_mode ?? "off"),
      max_chain_legs: String(bot.max_chain_legs ?? 4),
    });
    setShowCfg((v) => !v);
  };

  const saveCfg = () => {
    const payload: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(cfg)) {
      payload[k] = k === "trade_mode" || k === "chain_mode" || k === "max_chain_legs" ? v : Number(v);
    }
    onSaveConfig(bot.symbol, payload);
  };

  const pos = bot.position;
  const isLong = pos?.direction === "LONG";
  const markPrice = bot.current_price ?? pos?.entry_price ?? null;
  const notional =
    pos && markPrice != null ? pos.remaining_qty * markPrice : null;
  const margin = notional != null && bot.leverage ? notional / bot.leverage : null;
  const unrealizedPnl = pos && bot.current_price
    ? isLong
      ? (bot.current_price - pos.entry_price) * pos.remaining_qty
      : (pos.entry_price - bot.current_price) * pos.remaining_qty
    : null;

  return (
    <Card className="border border-zinc-800 bg-zinc-900 text-white">
      <CardHeader className="flex flex-col gap-2 space-y-0 p-4 pb-2 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between sm:p-6 sm:pb-2">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => onOpenManual?.(bot.symbol)}
            className="group inline-flex items-center gap-1.5 rounded-md px-1 py-0.5 -mx-1 text-left transition hover:bg-zinc-800"
            title="Открыть график и ручной одноразовый вход"
          >
            <span className="text-lg font-bold leading-none tracking-tight group-hover:text-sky-300">{bot.symbol}</span>
            {onOpenManual && (
              <span className="text-[10px] font-semibold uppercase tracking-wide text-zinc-500 group-hover:text-sky-300">
                график
              </span>
            )}
          </button>
          <Badge variant={bot.mode === "live" ? "destructive" : "secondary"} className="text-xs">
            {bot.mode.toUpperCase()}
          </Badge>
          <Badge variant={bot.is_running ? "default" : "outline"} className="text-xs">
            {bot.is_running ? "● RUNNING" : "○ STOPPED"}
          </Badge>
          {String(bot.chain_mode ?? "off") === "fee_addon_x2" && (
            <Badge
              variant="secondary"
              className="text-xs bg-yellow-900/40 text-yellow-300 border-yellow-500/30"
              title="chain_mode: fee_addon_x2 — удвоение позиции на каждом шаге реверс-цепочки"
            >
              2x
            </Badge>
          )}
          {bot.is_running && bot.stop_requested && (
            <Badge
              variant="destructive"
              className="text-xs"
              title="Мягкая остановка: новые входы запрещены. Текущая позиция доводится по логике бота (TP/SL/reverse-цепочка), поэтому после Stop количество позиций может ещё меняться. Бот выйдет, когда станет флэт."
            >
              ⏳ STOPPING · ждёт флэт
            </Badge>
          )}
          {!bot.is_running && bot.stop_reason && (
            <Badge
              variant="destructive"
              className="text-xs"
              title={`Причина самоостановки: ${bot.stop_reason}`}
            >
              ⚠ {STOP_REASON_LABELS[bot.stop_reason] ?? bot.stop_reason}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-1.5 self-start sm:self-auto shrink-0">
        <Button
          size="sm"
          variant={bot.is_running ? "destructive" : "default"}
          onClick={onToggle}
          disabled={isToggling}
          className="h-7 px-3"
        >
          {isToggling ? <><RefreshCw className="w-3 h-3 mr-1 animate-spin" />...</> :
           bot.is_running ? <><Square className="w-3 h-3 mr-1" />Stop</> : <><Play className="w-3 h-3 mr-1" />Start</>}
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={openCfg}
          className="h-7 px-2 border-zinc-700 text-zinc-300 hover:bg-zinc-800"
          title="Настройки бота"
        >
          <Settings className="w-3 h-3" />
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={onKill}
          disabled={isToggling || !bot.is_running}
          className="h-7 px-2 border-red-700 text-red-300 hover:bg-red-900/40"
          title="Жёстко убить процесс (позиции/ордера на бирже остаются)"
        >
          <Zap className="w-3 h-3" />
        </Button>
        <button
          onClick={() => onDelete(bot.symbol)}
          className="p-2 rounded hover:bg-red-900/50 transition-colors text-zinc-500 hover:text-red-400"
          title="Delete bot"
        >
          <Trash2 className="w-3.5 h-3.5" />
        </button>
        </div>
      </CardHeader>

      <CardContent className="space-y-3 p-4 pt-0 sm:p-6 sm:pt-0">
        <div className="flex justify-between text-sm">
          <span className="text-zinc-400">Price</span>
<span className="font-mono font-semibold">
             {bot.current_price != null ? `$${bot.current_price.toLocaleString()}` : "—"}
           </span>
        </div>
        {indicator && !indicator.error ? (
          <>
            <div className="flex justify-between text-sm">
              <span
                className="text-zinc-400"
                title={`ATR(14) в % от цены — волатильность символа. Режим: положение текущего ATR% в собственной истории (${indicator.atr_percentile != null ? `перцентиль ${(indicator.atr_percentile * 100).toFixed(0)}%` : "нет данных"}). Справочно, на торговлю не влияет.`}
              >
                ATR 14
              </span>
              <span className="flex items-center gap-1.5 font-mono">
                {indicator.atr_pct != null ? `${indicator.atr_pct.toFixed(2)}%` : "—"}
                <span className={`rounded border px-1.5 py-0.5 text-[10px] ${
                  indicator.atr_regime === "LOW" ? "bg-sky-500/15 text-sky-300 border-sky-500/40"
                    : indicator.atr_regime === "MID" ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/40"
                      : indicator.atr_regime === "HIGH" ? "bg-amber-500/15 text-amber-300 border-amber-500/40"
                        : "bg-zinc-800 text-zinc-400 border-zinc-700"
                }`}>
                  {indicator.atr_regime ?? "—"}
                </span>
              </span>
            </div>
            <div className="flex justify-between text-sm">
              <span
                className="text-zinc-400"
                title="EMA20 по close: цена выше/ниже средней и наклон за последние 10 баров. Справочно, на торговлю не влияет."
              >
                EMA20
              </span>
              <span className="flex items-center gap-1.5 font-mono">
                <span className="text-zinc-300">{fmtPrice(indicator.ema20)}</span>
                <span className={indicator.ema_dev_pct == null ? "text-zinc-500" : indicator.ema_dev_pct >= 0 ? "text-emerald-400" : "text-red-400"}>
                  {indicator.ema_dev_pct != null ? `${indicator.ema_dev_pct >= 0 ? "+" : ""}${indicator.ema_dev_pct.toFixed(2)}%` : "—"}
                </span>
                <span className={indicator.ema_trend === "up" ? "text-emerald-400" : indicator.ema_trend === "down" ? "text-red-400" : "text-zinc-500"}>
                  {indicator.ema_trend === "up" ? "↑" : indicator.ema_trend === "down" ? "↓" : indicator.ema_trend === "flat" ? "→" : "—"}
                </span>
              </span>
            </div>
          </>
        ) : (
          <div className="flex justify-between text-sm text-zinc-600" title={indicator?.error || "Нет данных ATR/EMA20"}>
            <span>ATR 14 / EMA20</span>
            <span>нет данных</span>
          </div>
        )}
        <div className="flex justify-between text-sm">
          <span className="text-zinc-400">Heartbeat</span>
          <span className="text-zinc-300">{heartbeatAge(bot.last_heartbeat)}</span>
        </div>

        {bot.llm_status && (
          <div className="flex flex-wrap gap-1 items-center text-xs">
            <span className="text-zinc-400 mr-1">AI</span>
            {llmProviderBadges(bot.llm_status)}
          </div>
        )}

        <div className="flex flex-wrap gap-1 pt-1">
          {[
            `${bot.leverage}x`,
            `Risk ${bot.risk_pct}%`,
            `SL ${bot.sl_pct}%`,
            `TP1 ${bot.tp1_pct}%`,
            `TP2 ${bot.tp2_pct}%`,
            bot.timeframe,
          ].map((label) => (
            <span key={label} className="px-2 py-0.5 rounded-full bg-zinc-800 text-zinc-300 text-xs">
              {label}
            </span>
          ))}
        </div>

        {pos && !trades.some(t => t.symbol === bot.symbol && t.entry_price === pos.entry_price && t.status === "rejected") ? (
          <div className="rounded-lg bg-zinc-800 p-3 space-y-2 mt-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-zinc-400">OPEN POSITION</span>
              <Badge variant={isLong ? "default" : "destructive"} className="text-xs">
                {pos.direction}
              </Badge>
            </div>
            <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-sm">
              <span className="text-zinc-400">Entry</span>
              <span className="font-mono text-right">${fmt(pos.entry_price, 4)}</span>
              <span className="text-zinc-400">Qty</span>
              <span className="font-mono text-right">{pos.remaining_qty}</span>
              <span className="text-zinc-400" title="Текущая стоимость остатка позиции: количество × текущая цена">Размер, $</span>
              <span className="font-mono text-right">
                {notional != null ? `$${fmt(notional, 2)}` : "—"}
              </span>
              <span className="text-zinc-400" title={`Маржа = стоимость позиции / плечо (${bot.leverage}x)`}>Маржа, $</span>
              <span className="font-mono text-right">
                {margin != null ? `$${fmt(margin, 3)}` : "—"}
              </span>
              <span className="text-zinc-400">SL</span>
              <span className="font-mono text-right text-red-400">${fmt(pos.sl_price, 4)}</span>
              <span className="text-zinc-400">TP1</span>
              <span className="font-mono text-right text-green-400">${fmt(pos.tp1_price, 4)}</span>
              <span className="text-zinc-400">TP2</span>
              <span className="font-mono text-right text-green-400">${fmt(pos.tp2_price, 4)}</span>
              {unrealizedPnl != null && (
                <>
                  <span className="text-zinc-400">Unrealized PnL</span>
                  <span className={`font-mono text-right font-semibold ${unrealizedPnl >= 0 ? "text-green-400" : "text-red-400"}`}>
                    {unrealizedPnl >= 0 ? "+" : ""}{fmt(unrealizedPnl, 4)} USDT
                  </span>
                </>
              )}
            </div>
            {pos.tp1_hit && (
              <span className="text-xs text-yellow-400">● TP1 hit — SL at breakeven</span>
            )}
          </div>
        ) : (
          <div className="rounded-lg bg-zinc-800 p-3 text-center text-zinc-500 text-sm mt-2">
            No open position
          </div>
        )}

        {showCfg && (
          <div className="rounded-lg bg-zinc-800 p-3 space-y-2 mt-2">
            <div className="text-xs font-semibold text-zinc-400">CONFIG</div>
            <div className="grid grid-cols-2 gap-x-3 gap-y-2 text-xs">
              {([
                ["leverage", "Плечо"],
                ["risk_pct", "Риск %"],
                ["sl_pct", "SL %"],
                ["tp1_pct", "TP1 %"],
                ["position_size_usd", "Маржа $ (0=дефолт)"],
              ] as [string, string][]).map(([key, label]) => (
                <label key={key} className="flex flex-col gap-0.5">
                  <span className="text-zinc-400">{label}</span>
                  <input
                    value={cfg[key] ?? ""}
                    onChange={(e) => setCfg((c) => ({ ...c, [key]: e.target.value }))}
                    className="rounded border border-zinc-700 bg-zinc-900 px-1 py-0.5 font-mono"
                  />
                </label>
              ))}
              <label className="flex flex-col gap-0.5">
                <span className="text-zinc-400">trade_mode</span>
                <select
                  value={cfg.trade_mode ?? "manual"}
                  onChange={(e) => setCfg((c) => ({ ...c, trade_mode: e.target.value }))}
                  className="rounded border border-zinc-700 bg-zinc-900 px-1 py-0.5"
                >
                  <option value="manual">manual</option>
                  <option value="auto">auto</option>
                </select>
              </label>
              <label className="flex flex-col gap-0.5">
                <span className="text-zinc-400">chain_mode</span>
                <select
                  value={cfg.chain_mode ?? "off"}
                  onChange={(e) => setCfg((c) => ({ ...c, chain_mode: e.target.value }))}
                  className="rounded border border-zinc-700 bg-zinc-900 px-1 py-0.5"
                  title="off — обычная логика; fee_addon_x2 — удвоение позиции на каждом шаге реверс-цепочки"
                >
                  <option value="off">off</option>
                  <option value="fee_addon_x2">fee_addon_x2 (2×)</option>
                </select>
              </label>
              <label className="flex flex-col gap-0.5">
                <span className="text-zinc-400">max_chain_legs</span>
                <select
                  value={cfg.max_chain_legs ?? "4"}
                  onChange={(e) => setCfg((c) => ({ ...c, max_chain_legs: e.target.value }))}
                  className="rounded border border-zinc-700 bg-zinc-900 px-1 py-0.5 font-mono text-[11px]"
                  title="Макс. число ног в реверс-цепочке (включая исходную): 1 = без реверсов, <= 0 = без лимита"
                >
                  <option value="0">0 (без лимита)</option>
                  <option value="1">1 (без реверсов)</option>
                  <option value="2">2</option>
                  <option value="3">3</option>
                  <option value="4">4 (по умолчанию)</option>
                  <option value="5">5</option>
                  <option value="6">6</option>
                  <option value="8">8</option>
                  <option value="10">10</option>
                </select>
              </label>
            </div>
            <div className="flex gap-2 pt-1 items-center">
              <Button size="sm" onClick={saveCfg} className="h-7">Save</Button>
              <span className="text-[11px] text-zinc-500">применяется после Stop → Start</span>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

// ── Stats Row ────────────────────────────────────────────────────────────────

function StatsRow({ stats, account }: { stats: Stats[]; account: AccountSnapshot }) {
  const totalPnl = stats.reduce((s, x) => s + x.total_pnl, 0);
  const totalTrades = stats.reduce((s, x) => s + x.total, 0);
  const totalWins = stats.reduce((s, x) => s + x.wins, 0);

  return (
    <div className="grid grid-cols-2 gap-3 md:grid-cols-4 md:gap-4 xl:grid-cols-8">
      {[
        { icon: <DollarSign className="w-4 h-4" />, label: "Total PnL", value: `${totalPnl >= 0 ? "+" : ""}${fmt(totalPnl, 2)} USDT`, color: totalPnl >= 0 ? "text-green-400" : "text-red-400" },
        { icon: <Wallet className="w-4 h-4" />, label: "Баланс (биржа)", value: account.wallet > 0 ? `$${fmt(account.wallet, 2)}` : "—", color: "text-white" },
        { icon: <Coins className="w-4 h-4" />, label: "Маржа всего", value: account.margin > 0 ? `$${fmt(account.margin, 3)}` : "—", color: "text-white" },
        { icon: <TrendingUp className="w-4 h-4" />, label: "Открытый PnL", value: `${account.upnl >= 0 ? "+" : ""}${fmt(account.upnl, 3)} USDT`, color: account.upnl >= 0 ? "text-green-400" : "text-red-400" },
        { icon: <Layers className="w-4 h-4" />, label: "Открытые сделки", value: String(account.open_trades), color: "text-white" },
        { icon: <BarChart2 className="w-4 h-4" />, label: "Total Trades", value: String(totalTrades), color: "text-white" },
        { icon: <TrendingUp className="w-4 h-4" />, label: "Win Rate", value: totalTrades ? `${((totalWins / totalTrades) * 100).toFixed(1)}%` : "—", color: "text-white" },
        { icon: <Activity className="w-4 h-4" />, label: "Symbols", value: String(stats.length), color: "text-white" },
      ].map(({ icon, label, value, color }) => (
        <Card key={label} className="border border-zinc-800 bg-zinc-900">
          <CardContent className="pt-4 pb-3">
            <div className="flex items-center gap-1.5 text-xs text-zinc-400 mb-1">
              {icon}<span className="truncate">{label}</span>
            </div>
            <div className={`font-mono text-lg font-bold sm:text-2xl ${color}`}>{value}</div>
          </CardContent>
        </Card>
      ))}
    </div>
  );
}

// ── PnL Chart ────────────────────────────────────────────────────────────────

function PnlChart({ trades }: { trades: Trade[] }) {
  const closed = [...trades]
    .filter((t) => !t.is_open && t.pnl != null && t.status !== "rejected")
    .sort((a, b) => new Date(a.entry_time).getTime() - new Date(b.entry_time).getTime());

  let cumulative = 0;
  const data = closed.map((t) => {
    cumulative += t.pnl!;
    return {
      time: fmtTime(t.entry_time),
      pnl: parseFloat(cumulative.toFixed(4)),
      trade_pnl: t.pnl,
    };
  });

  if (!data.length) return (
    <div className="flex items-center justify-center h-48 text-zinc-500">No closed trades yet</div>
  );

  return (
    <ResponsiveContainer width="100%" height={220}>
      <LineChart data={data} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="#27272a" />
        <XAxis dataKey="time" tick={{ fill: "#71717a", fontSize: 10 }} />
        <YAxis tick={{ fill: "#71717a", fontSize: 10 }} width={60} />
        <Tooltip
          contentStyle={{ background: "#18181b", border: "1px solid #3f3f46", color: "#fff" }}
          formatter={(v: number) => [`${v >= 0 ? "+" : ""}${v.toFixed(4)} USDT`]}
        />
        <ReferenceLine y={0} stroke="#52525b" />
        <Line type="monotone" dataKey="pnl" stroke="#22c55e" dot={false} strokeWidth={2} />
      </LineChart>
    </ResponsiveContainer>
  );
}

// ── Trades Table ─────────────────────────────────────────────────────────────

type ReasonBadge = {
  variant: "default" | "secondary" | "destructive" | "outline";
  label: string;
  title?: string;
  className?: string;
};

function reasonBadge(reason: string): ReasonBadge {
  switch (reason) {
    case "TP1":
    case "TP2":
      return { variant: "default", label: reason };
    case "SL":
      return { variant: "destructive", label: reason };
    case "REVERSE_BE":
      return {
        variant: "secondary",
        label: "Reverse BE",
        title: "reverse cycle closed at the break-even target (≈ fees only)",
        className: "bg-blue-600/20 text-blue-300 border-blue-500/40",
      };
    case "REVERSE_BACKSTOP":
      return {
        variant: "destructive",
        label: "Reverse backstop",
        title: "reverse leg was closed by the exchange backstop — a real loss",
        className: "bg-orange-600/20 text-orange-300 border-orange-500/40",
      };
    case "REVERSE_CHAIN_STOP":
      return {
        variant: "secondary",
        label: "Reverse chain stop",
        title: "reverse chain limit reached — the bot force-closed the position at market",
        className: "bg-amber-600/20 text-amber-300 border-amber-500/40",
      };
    case "REVERSE_CUM_LOSS_CAP":
      return {
        variant: "destructive",
        label: "Cum-loss cap",
        title: "cumulative cycle loss reached the % of deposit cap — the bot force-closed the whole reverse cycle at market",
        className: "bg-red-600/20 text-red-300 border-red-500/40",
      };
    case "REVERSE":
      return {
        variant: "secondary",
        label: "Reverse",
        className: "bg-amber-600/20 text-amber-300 border-amber-500/40",
      };
    default:
      return { variant: reason.startsWith("TP") ? "default" : "destructive", label: reason };
  }
}

function isBreakEven(t: Trade): boolean {
  return t.pnl != null && Math.abs(t.pnl) <= (t.commission ?? 0) + 0.005;
}

function grossPnl(t: Trade): number | null {
  return t.pnl == null ? null : t.pnl + (t.commission ?? 0);
}

// Модалка «Добавить/убавить объём». Обязательный двухшаговый сценарий:
//   1) «Пересчитать» — preview: бот считает новые SL/TP, НЕ трогая биржу;
//   2) «Отправить» — execute: реальный MARKET + переустановка TP/backstop.
// Пока не нажали «Пересчитать», отправить нельзя — так исключаем слепую
// операцию с объёмом, который пользователь не видел в новых уровнях.
function ScaleVolumeModal({ trade, bots, onClose }: { trade: Trade; bots: Bot[]; onClose: () => void }) {
  const [amount, setAmount] = useState("");
  const [mode, setMode] = useState<"add" | "reduce">("add");
  const [preview, setPreview] = useState<ScaleResult | null>(null);
  const [done, setDone] = useState<ScaleResult | null>(null);
  const [busy, setBusy] = useState<"preview" | "execute" | null>(null);
  const [error, setError] = useState<string | null>(null);

  const amountNum = Number(amount);
  const amountValid = Number.isFinite(amountNum) && amountNum > 0;
  const isReduce = mode === "reduce";
  // Команду объёма исполняет процесс бота через data/scale_cmd; если бот
  // остановлен, сервис ждёт ответ 30 с и отдаёт «бот не ответил». Отказываем
  // сразу на фронте. Блокируем только когда статус бота точно известен.
  const symbolBots = bots.filter((b) => b.symbol === trade.symbol && b.mode === trade.mode);
  const botStopped = symbolBots.length > 0 && symbolBots.every((b) => !b.is_running);
  const stoppedMsg = "Бот остановлен — команду объёма некому исполнить. Запустите бота и повторите.";

  const resetCalc = () => { setPreview(null); setDone(null); setError(null); };

  async function handlePreview() {
    if (botStopped) { setError(stoppedMsg); return; }
    if (!amountValid) { setError("Введите сумму больше 0"); return; }
    setBusy("preview"); setError(null); setPreview(null); setDone(null);
    try {
      const r = isReduce
        ? await scaleReducePreview(trade.symbol, amountNum)
        : await scalePreview(trade.symbol, amountNum);
      if (!r.ok) setError(r.error || "Не удалось пересчитать");
      else setPreview(r);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  async function handleExecute() {
    if (botStopped) { setError(stoppedMsg); return; }
    if (!preview || !amountValid) return;
    setBusy("execute"); setError(null);
    try {
      const r = isReduce
        ? await scaleReduceExecute(trade.symbol, amountNum)
        : await scaleExecute(trade.symbol, amountNum);
      if (!r.ok) setError(r.error || "Не удалось выполнить");
      else setDone(r);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  const before = preview?.before;
  const plan = preview?.plan;
  const after = done?.after;
  const warnings = done?.warnings ?? preview?.warnings ?? [];

  const afterLabel = isReduce ? "После убавления" : "После добавки";

  // Денежный формат со знаком: отрицательное — убыток (красным в UI не красим,
  // чтобы не перегружать таблицу, но минус явно виден).
  const usd = (v?: number | null) =>
    v == null ? "—" : `${v < 0 ? "−" : ""}$${fmt(Math.abs(v), 2)}`;

  const rows: [string, string, string][] = before && plan ? [
    ["Средний вход", `$${fmtPrice(before.entry)}`, `$${fmtPrice(plan.new_entry)}`],
    ["Объём", `${before.qty ?? "—"}`, `${plan.new_qty ?? "—"}`],
    ["Стоп (виртуальный SL)", `$${fmtPrice(before.sl)}`, `$${fmtPrice(plan.new_sl)}`],
    ["Стоп биржевой (backstop)", before.sl_backstop ? `$${fmtPrice(before.sl_backstop)}` : "—", `$${fmtPrice(plan.new_sl_backstop)}`],
    ["Тейк-профит (TP)", `$${fmtPrice(before.tp)}`, `$${fmtPrice(plan.new_tp)}`],
    ["До SL", before.sl_dist_pct != null ? `${before.sl_dist_pct}%` : "—", plan.new_sl_dist_pct != null ? `${plan.new_sl_dist_pct}%` : "—"],
    ["До TP", before.tp_dist_pct != null ? `${before.tp_dist_pct}%` : "—", plan.new_tp_dist_pct != null ? `${plan.new_tp_dist_pct}%` : "—"],
    ["Убыток текущей ноги при SL, $", usd(before.leg_loss_usd), usd(plan.new_leg_loss_usd)],
    ["Убыток по позиции при SL, $", usd(before.position_loss_usd), usd(plan.new_position_loss_usd)],
    ["До лимита убытка", before.cap_dist_pct != null ? `${before.cap_dist_pct}%` : "—", plan.new_cap_dist_pct != null ? `${plan.new_cap_dist_pct}%` : "—"],
  ] : [];

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" onClick={onClose}>
      <div
        className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-xl border border-zinc-700 bg-zinc-900 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-4">
          <div>
            <h3 className="text-base font-semibold text-zinc-100">
              {isReduce ? "Уменьшить объём" : "Добавить объём"} · {trade.symbol}
            </h3>
            <p className="text-xs text-zinc-500">
              {trade.direction} · текущий вход ${fmtPrice(trade.entry_price)} · объём {trade.qty}
            </p>
          </div>
          <Button variant="outline" size="sm" onClick={onClose}>Закрыть</Button>
        </div>

        <div className="space-y-4 p-5">
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <label className="text-xs text-zinc-400">Режим:</label>
              <div className="inline-flex items-center border border-zinc-700 rounded-md bg-zinc-950">
                <button
                  onClick={() => { setMode("add"); resetCalc(); }}
                  className={`px-3 py-1 text-xs text-zinc-300 transition-colors ${
                    isReduce ? "text-zinc-500 bg-zinc-900" : "bg-emerald-900/20 text-emerald-300"
                  }`}
                >Добавить</button>
                <button
                  onClick={() => { setMode("reduce"); resetCalc(); }}
                  className={`px-3 py-1 text-xs text-zinc-300 transition-colors ${
                    isReduce ? "bg-emerald-900/20 text-emerald-300" : "text-zinc-500 bg-zinc-900"
                  }`}
                >Уменьшить</button>
              </div>
            </div>
            <label className="text-xs text-zinc-400">
              Сумма {isReduce ? "убавления" : "добавки"}, USDT (это размер позиции, не маржа)
            </label>
            <div className="flex flex-col gap-2 sm:flex-row">
              <input
                type="number"
                min="0"
                step="0.01"
                placeholder={isReduce ? "например 10" : "например 5"}
                value={amount}
                onChange={(e) => { setAmount(e.target.value); resetCalc(); }}
                className="rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 focus:border-sky-500 focus:outline-none sm:w-48"
              />
              <Button size="sm" onClick={() => void handlePreview()} disabled={!amountValid || busy !== null}>
                {busy === "preview" ? <RefreshCw className="w-4 h-4 mr-1.5 animate-spin" /> : <RefreshCw className="w-4 h-4 mr-1.5" />}
                Пересчитать
              </Button>
            </div>
            <p className="text-[11px] text-zinc-500">
              Сначала «Пересчитать» — увидите новые SL/TP и расстояние до цены. Кнопка отправки появится только после расчёта.
              {isReduce && " Остаток позиции должен остаться больше 0."}
            </p>
            {botStopped && (
              <div className="rounded-md border border-amber-700/50 bg-amber-900/20 px-3 py-2 text-xs text-amber-200">
                {stoppedMsg}
              </div>
            )}
          </div>

          {error && (
            <div className="rounded-md border border-red-700/50 bg-red-900/30 px-3 py-2 text-xs text-red-200">{error}</div>
          )}

          {before && plan && (
            <div className="overflow-x-auto rounded-lg border border-zinc-800">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-zinc-800 text-xs text-zinc-500">
                    <th className="px-3 py-2 text-left">Параметр</th>
                    <th className="px-3 py-2 text-right">Сейчас</th>
                    <th className="px-3 py-2 text-right">{afterLabel}</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map(([label, a, b]) => (
                    <tr key={label} className="border-b border-zinc-800/50">
                      <td className="px-3 py-1.5 text-xs text-zinc-400">{label}</td>
                      <td className="px-3 py-1.5 text-right font-mono text-xs text-zinc-400">{a}</td>
                      <td className="px-3 py-1.5 text-right font-mono text-xs text-sky-300">{b}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {warnings.length > 0 && (
            <div className="rounded-md border border-amber-700/50 bg-amber-900/20 px-3 py-2 text-xs text-amber-200">
              <div className="mb-1 flex items-center gap-1 font-semibold">
                <AlertTriangle className="h-3.5 w-3.5" /> Предупреждения
              </div>
              <ul className="list-disc space-y-0.5 pl-4">
                {warnings.map((w, i) => <li key={i}>{w}</li>)}
              </ul>
            </div>
          )}

          {preview && !done && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs text-zinc-500">
                {isReduce
                  ? `Освободится маржи ≈ ${fmt(plan?.margin_usd ?? 0, 2)} · нотионал после ≈ ${fmt(plan?.new_notional_usd, 2)}`
                  : `Нужно маржи ≈ <span className="font-mono text-zinc-300">${fmt(plan?.margin_usd, 2)}</span> · нотионал после ≈ <span className="font-mono text-zinc-300">${fmt(plan?.new_notional_usd, 2)}</span>`}
              </div>
              <Button
                size="sm"
                onClick={() => void handleExecute()}
                disabled={busy !== null}
                className="bg-emerald-600 text-white hover:bg-emerald-500"
              >
                {busy === "execute" ? <RefreshCw className="w-4 h-4 mr-1.5 animate-spin" /> : <Zap className="w-4 h-4 mr-1.5" />}
                {isReduce ? "Уменьшить на биржу" : "Отправить на биржу"}
              </Button>
            </div>
          )}

          {done && after && (
            <div className="rounded-md border border-emerald-700/50 bg-emerald-900/20 px-3 py-2 text-xs text-emerald-200">
              <div className="mb-1 flex items-center gap-1 font-semibold">
                <CheckCircle2 className="h-3.5 w-3.5" /> Готово
              </div>
              {isReduce
                ? `Объём уменьшен с ${before?.qty ?? "??"} до ${after.qty}, вход ${fmtPrice(after.entry)}, SL ${fmtPrice(after.sl)}, TP ${fmtPrice(after.tp)}.`
                : `Объём ${after.qty}, вход ${fmtPrice(after.entry)}, SL ${fmtPrice(after.sl)}, TP ${fmtPrice(after.tp)}.`}
              {" "}Исполнено {after.filled_qty} @ ${fmtPrice(after.vwap)}.
              {" "}TP {after.tp_placed ? "поставлен" : "не поставлен (см. лог бота)"}.
              {" "}При SL: нога {usd(after.leg_loss_usd)}, позиция {usd(after.position_loss_usd)}.
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function TradesTable({ trades, bots, onOpenManual }: { trades: Trade[]; bots: Bot[]; onOpenManual?: (symbol: string) => void }) {
  const isManualOrder = (t: Trade) => String(t.preset ?? "").trim().toLowerCase() === "manual";
  const sumPnl = trades.reduce((acc, t) => acc + (t.pnl ?? 0), 0);
  const sumCommission = trades.reduce((acc, t) => acc + (t.commission ?? 0), 0);
  const sumGross = sumPnl + sumCommission;
  const beCount = trades.filter((t) => t.exit_reason === "REVERSE_BE").length;
  const backstopCount = trades.filter((t) => t.exit_reason === "REVERSE_BACKSTOP").length;
  const tpCount = trades.filter((t) => t.exit_reason?.startsWith("TP")).length;
  const slCount = trades.filter((t) => t.exit_reason === "SL").length;
  const [scaleTrade, setScaleTrade] = useState<Trade | null>(null);

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-x-2 px-1 text-[11px] text-zinc-500">
        <span>{trades.length} trades</span>
        <span>·</span>
        <span>
          Σ gross{" "}
          <span className={`font-mono font-semibold ${sumGross >= 0 ? "text-green-400" : "text-red-400"}`}>
            {sumGross >= 0 ? "+" : ""}{fmt(sumGross, 4)}
          </span>
        </span>
        <span>·</span>
        <span>Σ fees <span className="font-mono">{fmt(sumCommission, 4)}</span></span>
        <span>·</span>
        <span>
          Σ net{" "}
          <span className={`font-mono font-semibold ${sumPnl >= 0 ? "text-green-400" : "text-red-400"}`}>
            {sumPnl >= 0 ? "+" : ""}{fmt(sumPnl, 4)}
          </span>
        </span>
        <span>·</span>
        <span>BE {beCount}</span>
        <span>·</span>
        <span>backstop {backstopCount}</span>
        <span>·</span>
        <span>TP {tpCount}</span>
        <span>·</span>
        <span>SL {slCount}</span>
      </div>
      <div className="overflow-auto rounded-lg border border-zinc-800">
        <Table className="min-w-[1450px]">
          <TableHeader>
            <TableRow className="border-zinc-800 hover:bg-transparent">
              {["Symbol", "Dir", "Entry", "Exit", "Qty", "Size $", "SL", "TP1", "TP2", "Gross", "Fees", "Net", "Leg", "Cycle", "Legs", "Reason", "Mode", "Тип", "Open (Киев)", "Close (Киев)", "Действие"].map((h) => (
                <TableHead key={h} className="text-zinc-400 text-xs" title={h === "Size $" ? "Стоимость позиции: количество × цена входа" : h === "Тип" ? "Ручной ордер (preset=manual) или автоматический сигнал" : undefined}>{h}</TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {trades.length === 0 && (
              <TableRow><TableCell colSpan={21} className="text-center text-zinc-500 py-8">No trades</TableCell></TableRow>
            )}
            {trades.map((t) => {
              const gross = grossPnl(t);
              const grossBe = gross != null && Math.abs(gross) <= 0.005;
              // Одиночная нога = весь цикл: если бот не записал leg/cycle,
              // показываем net сделки, а не прочерк (иначе закрытая по TP1/SL
              // строка выглядит как «незакрытая»).
              const legPnl = t.leg_pnl ?? ((t.chain_depth ?? 1) <= 1 ? t.pnl : null);
              const cyclePnl = t.cycle_pnl ?? t.pnl;
              return (
              <TableRow key={t.id} className="border-zinc-800 hover:bg-zinc-800/50">
                <TableCell className="font-semibold text-sm">
                  <button
                    type="button"
                    onClick={() => onOpenManual?.(t.symbol)}
                    className="rounded px-1 py-0.5 -mx-1 text-left transition hover:bg-zinc-700 hover:text-sky-300"
                    title="Открыть график и ручной одноразовый вход"
                  >
                    {t.symbol}
                  </button>
                </TableCell>
                <TableCell>
                  <Badge variant={t.direction === "LONG" ? "default" : "destructive"} className="text-xs">
                    {t.direction}
                  </Badge>
                </TableCell>
                <TableCell className="font-mono text-sm">${fmt(t.entry_price, 4)}</TableCell>
                <TableCell className="font-mono text-sm">{t.exit_price ? `$${fmt(t.exit_price, 4)}` : "—"}</TableCell>
                <TableCell className="font-mono text-sm">{t.qty}</TableCell>
                <TableCell className="font-mono text-sm text-zinc-300" title="количество × цена входа">
                  {t.qty != null && t.entry_price != null ? `$${fmt(t.qty * t.entry_price, 2)}` : "—"}
                </TableCell>
                <TableCell className={`font-mono text-sm ${t.sl_price != null ? "text-red-400" : "text-zinc-600"}`} title="Стоп-лосс (SL)">
                  {t.sl_price != null ? fmtPrice(t.sl_price) : "—"}
                </TableCell>
                <TableCell className={`font-mono text-sm ${t.tp1_price != null ? "text-green-400" : "text-zinc-600"}`} title="Тейк-профит 1 (TP1)">
                  {t.tp1_price != null ? fmtPrice(t.tp1_price) : "—"}
                </TableCell>
                <TableCell className={`font-mono text-sm ${t.tp2_price != null ? "text-green-400" : "text-zinc-600"}`} title="Тейк-профит 2 (TP2)">
                  {t.tp2_price != null ? fmtPrice(t.tp2_price) : "—"}
                </TableCell>
                <TableCell className={`font-mono text-sm font-semibold ${gross == null ? "" : grossBe ? "text-zinc-400" : gross >= 0 ? "text-green-400" : "text-red-400"}`}>
                  {gross == null ? "—" : (
                    <>
                      {gross >= 0 ? "+" : ""}{fmt(gross, 4)}
                      {grossBe && (
                        <span className="ml-1 text-[10px] font-normal text-zinc-500" title="price PnL ≈ 0 (break-even)">≈0</span>
                      )}
                    </>
                  )}
                </TableCell>
                <TableCell className="font-mono text-sm text-zinc-400">
                  {t.commission == null ? "—" : fmt(t.commission, 6)}
                </TableCell>
                <TableCell className={`font-mono text-sm font-semibold ${t.pnl == null ? "" : isBreakEven(t) ? "text-zinc-400" : t.pnl >= 0 ? "text-green-400" : "text-red-400"}`} title="net = gross − fees">
                  {t.pnl == null ? "—" : (
                    <>
                      {t.pnl >= 0 ? "+" : ""}{fmt(t.pnl, 4)}
                      {isBreakEven(t) && (
                        <span className="ml-1 text-[10px] font-normal text-zinc-500" title="net PnL within commissions (break-even)">≈0</span>
                      )}
                    </>
                  )}
                </TableCell>
                <TableCell className={`font-mono text-sm ${legPnl == null ? "text-zinc-600" : legPnl >= 0 ? "text-green-400" : "text-red-400"}`} title="PnL последней ноги цикла: у открытой ноги — текущий плавающий, у закрытой — реализованный">
                  {legPnl == null ? "—" : `${legPnl >= 0 ? "+" : ""}${fmt(legPnl, 4)}`}
                </TableCell>
                <TableCell className={`font-mono text-sm ${cyclePnl == null ? "text-zinc-600" : cyclePnl >= 0 ? "text-green-400" : "text-red-400"}`} title="Итог цикла на текущий момент: реализованные ноги + текущий PnL живой позиции. По этой цифре решаем, закрывать ли зависшую позицию вручную.">
                  {cyclePnl == null ? "—" : `${cyclePnl >= 0 ? "+" : ""}${fmt(cyclePnl, 4)}`}
                </TableCell>
                <TableCell className="text-zinc-400 text-xs" title="Число ног в цикле">
                  {t.chain_depth == null ? "—" : t.chain_depth}
                </TableCell>
                <TableCell>
                  {t.status === "rejected" ? (
                    <div className="flex flex-col gap-1">
                      <Badge variant="default" className="text-xs bg-blue-600/20 text-blue-300 border-blue-500/40">
                        ⛔ REJECTED{t.reject_reason ? ` (${t.reject_reason.split(":").pop()})` : ""}
                      </Badge>
                      {t.exit_reason && (() => {
                        const b = reasonBadge(t.exit_reason);
                        return (
                          <Badge variant={b.variant} title={b.title} className={`text-xs ${b.className ?? ""}`}>
                            sim: {b.label}
                          </Badge>
                        );
                      })()}
                    </div>
                  ) : (
                    <div className="flex flex-col gap-1">
                      {t.exit_reason && (() => {
                        const b = reasonBadge(t.exit_reason);
                        return (
                          <Badge variant={b.variant} title={b.title} className={`text-xs ${b.className ?? ""}`}>
                            {b.label}
                          </Badge>
                        );
                      })()}
                      {t.cycle_close_reason && (
                        <span
                          className="text-[10px] text-zinc-500 font-mono"
                          title="Причина завершения reverse-цикла (почему не пошли на следующий круг)"
                        >
                          {t.cycle_close_reason}
                        </span>
                      )}
                    </div>
                  )}
                </TableCell>
                <TableCell>
                  <Badge variant={t.mode === "live" ? "default" : "secondary"} className="text-xs">
                    {t.mode?.toUpperCase() || "—"}
                  </Badge>
                </TableCell>
                <TableCell>
                  {isManualOrder(t) ? (
                    <Badge
                      variant="outline"
                      className="whitespace-nowrap border-amber-500/50 bg-amber-500/15 text-xs text-amber-300"
                      title="Позиция открыта ручным ордером (preset=manual)"
                    >
                      Ручной ордер
                    </Badge>
                  ) : (
                    <span className="text-xs text-zinc-500">{t.preset || "—"}</span>
                  )}
                </TableCell>
                <TableCell className="text-zinc-400 text-xs">{fmtTime(t.entry_time)}</TableCell>
                <TableCell className="text-zinc-400 text-xs">{fmtTime(t.exit_time)}</TableCell>
                <TableCell>
                  {t.is_open && t.mode === "live" ? (
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-7 text-[11px]"
                      title="Добавить объём и приблизить SL/TP к текущей цене"
                      onClick={() => setScaleTrade(t)}
                    >
                      Объём
                    </Button>
                  ) : (
                    <span className="text-xs text-zinc-600">—</span>
                  )}
                </TableCell>
              </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </div>
      {scaleTrade && (
        <ScaleVolumeModal trade={scaleTrade} bots={bots} onClose={() => setScaleTrade(null)} />
      )}
    </div>
  );
}

// ── Per-symbol Stats Table ────────────────────────────────────────────────────

const REVERSE_COLUMNS = 6;

/**
 * Счётчики реверсов по символам: R1..R6.
 *
 * R_n = сколько раз в этом символе случался ИМЕННО n-й реверс, то есть
 * сколько циклов дошло до (n+1) ног. Цикл без реверсов (chain_depth=1) в
 * счётчики не попадает. Так у монеты с шестью циклами по два реверса
 * будет R1=6, R2=6, R3=0.
 *
 * chain_depth заполняется при закрытии цикла; у части старых сделок он NULL
 * (записи до фикса), такие циклы не учитываются ни в одной колонке.
 */
function countReverses(rows: Trade[]): Record<string, number[]> {
  const out: Record<string, number[]> = {};
  for (const tr of rows) {
    if (!tr.symbol || tr.is_open) continue;
    if (tr.status === "rejected") continue;
    const depth = Number(tr.chain_depth ?? 0) || 0;
    if (depth < 2) continue;
    const arr = (out[tr.symbol] ||= Array(REVERSE_COLUMNS).fill(0));
    for (let n = 1; n <= REVERSE_COLUMNS; n++) {
      if (depth >= n + 1) arr[n - 1]++;
    }
  }
  return out;
}

function StatsTable({ stats, reversals }: { stats: Stats[]; reversals: Record<string, number[]> }) {
  return (
    <div className="overflow-auto rounded-lg border border-zinc-800">
      <Table className="min-w-[900px]">
        <TableHeader>
          <TableRow className="border-zinc-800 hover:bg-transparent">
            {["Symbol", "Trades", "Wins", "Losses", "Win Rate", "Total PnL", "Avg Win", "Avg Loss",
              ...Array.from({ length: REVERSE_COLUMNS }, (_, i) => `R${i + 1}`)].map((h) => (
              <TableHead
                key={h}
                className={`${h.startsWith("R") ? "text-amber-400/90" : "text-zinc-400"} text-xs`}
                title={h.startsWith("R")
                  ? `Сколько раз в этом символе случался ${h.slice(1)}-й реверс (цикл дошёл до ${Number(h.slice(1)) + 1} ног)`
                  : undefined}
              >
                {h}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {stats.map((s) => {
            const r = reversals[s.symbol];
            return (
            <TableRow key={s.symbol} className="border-zinc-800 hover:bg-zinc-800/50">
              <TableCell className="font-bold">{s.symbol}</TableCell>
              <TableCell>{s.total}</TableCell>
              <TableCell className="text-green-400">{s.wins}</TableCell>
              <TableCell className="text-red-400">{s.losses}</TableCell>
              <TableCell className="font-semibold">{fmt(s.win_rate, 1)}%</TableCell>
              <TableCell className={`font-mono font-semibold ${s.total_pnl >= 0 ? "text-green-400" : "text-red-400"}`}>
                {s.total_pnl >= 0 ? "+" : ""}{fmt(s.total_pnl, 4)}
              </TableCell>
              <TableCell className="font-mono text-green-400">+{fmt(s.avg_win, 4)}</TableCell>
              <TableCell className="font-mono text-red-400">{fmt(s.avg_loss, 4)}</TableCell>
              {Array.from({ length: REVERSE_COLUMNS }, (_, i) => (
                <TableCell key={i} className="font-mono text-zinc-300">{r ? r[i] : 0}</TableCell>
              ))}
            </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </div>
  );
}

// ── Main Dashboard ────────────────────────────────────────────────────────────

const DEFAULT_CONFIG: BotConfig = {
  timeframe: "5m",
  leverage: 10,
  risk_pct: 1.0,
  sl_pct: 0.5,
  tp1_pct: 0.5,
  tp1_close_pct: 50,
  tp2_pct: 1.0,
  ema_fast: 9,
  ema_slow: 21,
  volume_ma_period: 20,
  volume_multiplier: 1.2,
  htf_enabled: false,
  htf_timeframe: "1h",
  htf_ema_fast: 9,
  htf_ema_slow: 21,
  auto_mode: true,
  paper_balance: 1000,
};

const TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"];
const STORAGE_KEY = "backtest_result";
const MANUAL_SYMBOL_KEY = "manual_trade_symbol_v1";
const MANUAL_SYMBOL_TTL_MS = 24 * 60 * 60 * 1000;

export default function Dashboard() {
  const [bots, setBots] = useState<Bot[]>([]);
  // Рекомендательные ATR/EMA20 по символам (ключ — symbol). На торговлю не влияют.
  const [indicators, setIndicators] = useState<Record<string, MarketIndicator>>({});
  const [indicatorsLoading, setIndicatorsLoading] = useState(true);
  const [trades, setTrades] = useState<Trade[]>([]);
  // Сырой список ВСЕХ сделок (включая rejected) — нужен BotCard, чтобы скрыть
  // позицию, открытую отклонённым сигналом. В `trades` rejected уже отфильтрованы,
  // поэтому проверка по нему никогда бы не нашла отклонённую сделку.
  const [allTradesRaw, setAllTradesRaw] = useState<Trade[]>([]);
  const [stats, setStats] = useState<Stats[]>([]);
  const [account, setAccount] = useState<AccountSnapshot>({ wallet: 0, upnl: 0, margin: 0, open_trades: 0 });
  const [internalAccount, setInternalAccount] = useState<InternalAccount | null>(null);
  const [internalTransactions, setInternalTransactions] = useState<InternalTransaction[]>([]);
  const [internalError, setInternalError] = useState<string | null>(null);
  const [internalLoading, setInternalLoading] = useState(false);
  const [clientDetail, setClientDetail] = useState<ClientDetail | null>(null);
  const [clientDetailUser, setClientDetailUser] = useState<RegisteredUser | null>(null);
  const [clientBalanceInput, setClientBalanceInput] = useState("");
  const [clientBalanceReason, setClientBalanceReason] = useState("");
  const [clientBusy, setClientBusy] = useState(false);
  const [clientPositions, setClientPositions] = useState<PositionView[]>([]);
  const [expandedPosition, setExpandedPosition] = useState<number | null>(null);
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [apiSecretInput, setApiSecretInput] = useState("");
  const [keyLabel, setKeyLabel] = useState("");
  const [giftAmount, setGiftAmount] = useState("");
  const [giftBusy, setGiftBusy] = useState(false);
  const [regUsers, setRegUsers] = useState<RegisteredUser[]>([]);
  const [regStats, setRegStats] = useState<RegistrationStats | null>(null);
  const [regLoading, setRegLoading] = useState(false);
  const [regError, setRegError] = useState<string | null>(null);
  const [regBusy, setRegBusy] = useState<number | null>(null);
  const [reverseCounts, setReverseCounts] = useState<Record<string, number[]>>({});
  const [loading, setLoading] = useState(true);
  const [lastRefresh, setLastRefresh] = useState<Date>(new Date());
  const [notice, setNotice] = useState<string | null>(null);
  const [optJobId, setOptJobId] = useState<string | null>(null);
  const [optJob, setOptJob] = useState<any | null>(null);
  const [optSymbol, setOptSymbol] = useState("BTCUSDT");
  const [optStart, setOptStart] = useState("2026-05-01");
  const [optEnd, setOptEnd] = useState("2026-06-13");
  const [optTrials, setOptTrials] = useState(100);
  const [optJobs, setOptJobs] = useState(1);
  // Фильтр по торговой паре
  const [selectedSymbol, setSelectedSymbol] = useState<string>("all");
  const [selectedReason, setSelectedReason] = useState<string>("all");
  const symbols = [...new Set([...bots.map(b => b.symbol), ...trades.map(t => t.symbol)])]
    .filter(Boolean)
    .sort();
  // Уникальные причины закрытия + псевдо-причина «OPEN» для незакрытых позиций
  const reasonOptions = Array.from(new Set(
    allTradesRaw.map(t => String(t.exit_reason || "").trim()).filter(Boolean)
  )).sort();
  const openTradesCount = allTradesRaw.filter(t => t.is_open && t.status !== "rejected").length;

  const filteredTrades = (() => {
    let out = selectedSymbol === "all"
      ? trades.filter((t) => t.status !== "rejected")
      : trades.filter((t) => t.status !== "rejected" && t.symbol === selectedSymbol);
    if (selectedReason === "__open__") {
      out = out.filter(t => t.is_open);
    } else if (selectedReason !== "all") {
      out = out.filter(t => String(t.exit_reason || "") === selectedReason);
    }
    return out;
  })();
  // ── Reverse-цепочки: видны прямо в дашборде, без логов ────────────────────
  const reverseOpen = allTradesRaw.filter(t => t.is_open && (t.chain_depth ?? 1) > 1);
  const reverseRecent = allTradesRaw
    .filter(t => (t.chain_depth ?? 1) > 1 || String(t.exit_reason || "").startsWith("REVERSE"))
    .slice()
    .sort((a, b) => String(b.exit_time || b.entry_time).localeCompare(String(a.exit_time || a.entry_time)))
    .slice(0, 8);
  const lastReverse = reverseRecent[0] || null;
  const IS_LIVE = import.meta.env.VITE_THEME === "live";
  // Глобальный режим флота (Ручной/Авто). Хранится на API-сервере своего env,
  // поэтому у LIVE и TESTNET переключатели независимы.
  const [fleetMode, setFleetMode] = useState<AutoModeState | null>(null);
  const [fleetModeBusy, setFleetModeBusy] = useState(false);
  // Символ, для которого открыт диалог ручной сделки. null — диалог закрыт.
  // Сам диалог ничего не переоткрывает после TP/SL: это только явное действие.
  // Сохраняем открытый символ, чтобы возврат на вкладку после перезагрузки
  // восстанавливал диалог; явное закрытие очищает сохранённое состояние.
  const [manualSymbol, setManualSymbol] = useState<string | null>(() => {
    try {
      const raw = window.localStorage.getItem(MANUAL_SYMBOL_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw) as { symbol?: unknown; ts?: unknown };
      if (typeof parsed.symbol !== "string" || !parsed.symbol) return null;
      if (typeof parsed.ts !== "number" || Date.now() - parsed.ts > MANUAL_SYMBOL_TTL_MS) return null;
      return parsed.symbol;
    } catch {
      return null;
    }
  });
  useEffect(() => {
    try {
      if (manualSymbol) {
        window.localStorage.setItem(
          MANUAL_SYMBOL_KEY,
          JSON.stringify({ symbol: manualSymbol, ts: Date.now() }),
        );
      } else {
        window.localStorage.removeItem(MANUAL_SYMBOL_KEY);
      }
    } catch {
      // localStorage может быть недоступен — работаем без восстановления.
    }
  }, [manualSymbol]);

  // Заказ, переданный в диалог (например, по клику в блоке «Ручные ордера»).
  const [manualDialogPrefill, setManualDialogPrefill] = useState<ManualOrder | null>(null);

  // Список ручных ордеров (включая лимитные) с удалением вручную.
  const [manualOrders, setManualOrders] = useState<ManualOrder[]>([]);
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const r = await fetchManualOrders(undefined, 100);
        if (!cancelled && Array.isArray(r.orders)) setManualOrders(r.orders);
      } catch {
        // API может быть недоступен — список молча пуст.
      }
    };
    void load();
    const id = window.setInterval(load, 5000);
    return () => { cancelled = true; window.clearInterval(id); };
  }, []);
  const cancelManualOrderById = async (id: number) => {
    try {
      const r = await cancelManualOrder(id);
      setManualOrders((prev) => prev.map((o) => (o.id === id ? r.order : o)));
    } catch {
      // Игнорируем: кнопка удаления для текущего состояния.
    }
  };
  // Inline backtest state
  const [btSymbol, setBtSymbol] = useState("BTCUSDT");
  const [btStartDate, setBtStartDate] = useState("2024-01-01");
  const [btEndDate, setBtEndDate] = useState("2024-04-01");
  const [btConfig, setBtConfig] = useState<BotConfig>(DEFAULT_CONFIG);
  const [btRunning, setBtRunning] = useState(false);
  const [btResult, setBtResult] = useState<BacktestResult | null>(null);
  const [btError, setBtError] = useState<string | null>(null);
  const [btResetKey, setBtResetKey] = useState(0);


  // Восстанавливаем результат из localStorage при монтировании
  useEffect(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        if (parsed && typeof parsed === "object" && "total_trades" in parsed) {
          setBtResult(parsed);
        }
      }
    } catch {
      // ignore
    }
  }, []);

  // Сохраняем результат в localStorage при изменении
  useEffect(() => {
    if (btResult) {
      try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify(btResult));
      } catch {
        // ignore
      }
    }
  }, [btResult]);

  // Режим флота: первичная загрузка + опрос (режим мог переключить другой вкладкой).
  const loadFleetMode = useCallback(async () => {
    try {
      const st = await fetchAutoMode();
      setFleetMode(st);
    } catch {
      // API недоступен — не затираем последнее известное состояние.
    }
  }, []);

  useEffect(() => {
    void loadFleetMode();
    const id = setInterval(() => { void loadFleetMode(); }, 30_000);
    return () => clearInterval(id);
  }, [loadFleetMode]);

  const changeFleetMode = useCallback(async (mode: FleetMode) => {
    if (fleetModeBusy || fleetMode?.mode === mode) return;
    setFleetModeBusy(true);
    // Оптимистично подсвечиваем выбранный режим; ответ сервера — источник правды.
    setFleetMode(prev => (prev ? { ...prev, mode } : { mode, updated_at: "" }));
    try {
      const st = await setAutoMode(mode);
      setFleetMode(st);
      setNotice(
        mode === "auto"
          ? "Авто-режим включён: боты запускаются и мягко останавливаются по trend-снимку (тренд 4h + риск разворота)."
          : mode === "manual"
            ? "Ручной режим включён: автоматические входы бота и relay остановлены. Доступны только разовые ручные заявки из диалога по символу."
            : "Полуавтоматический режим включён: обычные входы бота по сигналам работают, автоматика флота по тренду выключена.",
      );
    } catch (e) {
      setNotice(`Не удалось переключить режим: ${String(e)}`);
      await loadFleetMode();
    } finally {
      setFleetModeBusy(false);
    }
  }, [fleetMode?.mode, fleetModeBusy, loadFleetMode]);

  const load = useCallback(async () => {
    try {
      // Фильтруем на сервере по выбранной монете: клиентский фильтр по уже
      // загруженной странице иначе показывает меньше сделок, чем вкладка
      // Статистика (она агрегирует всю таблицу).
      const tradeSymbol = selectedSymbol === "all" ? undefined : selectedSymbol;
      // Запросы независимы: падение ЛЮБОГО из трёх раньше оставляло setBots
      // невызванным — дашборд показывал ноль карточек при живом API.
      const [b, t, s, rev, dd] = await Promise.allSettled([
        fetchBots(),
        fetchTrades(tradeSymbol, 1000),
        fetchStats(),
        // Отдельный запрос БЕЗ фильтра по монете: счётчики реверсов нужны по
        // всем символам сразу, а trades выше отфильтрован выбранным символом.
        fetchTrades(undefined, 1000),
        // Баланс и плавающий PnL с биржи (для верхних карточек).
        fetchDrawdown(),
      ]);
      if (b.status === "fulfilled" && Array.isArray(b.value)) {
        setBots(b.value);
        // Маржа = сумма notionals открытых позиций / плечо соответствующего бота.
        // API не отдаёт totalInitialMargin, а менять его код нельзя (рестарт
        // контейнера убьёт ботов) — считаем по тем же данным, что и карточки.
        const margin = b.value.reduce((sum, bot) => {
          const p = bot.position;
          const lev = Number(bot.leverage) || 0;
          if (!p || lev <= 0) return sum;
          const qty = Math.abs(Number(p.remaining_qty) || 0);
          const px = Number(p.entry_price) || 0;
          return sum + (qty * px) / lev;
        }, 0);
        setAccount(prev => ({ ...prev, margin }));
      }
      else if (b.status === "rejected") {
        console.error("[dashboard] не удалось загрузить /bots", b.reason);
        setBots([]);
      }
      if (dd.status === "fulfilled") {
        setAccount(prev => ({
          ...prev,
          wallet: Number(dd.value?.wallet) || 0,
          upnl: Number(dd.value?.upnl) || 0,
        }));
      } else {
        console.error("[dashboard] не удалось загрузить /live/drawdown", dd.reason);
      }
      if (t.status === "fulfilled") {
        const allTrades = Array.isArray(t.value?.trades) ? t.value.trades : [];
        setAllTradesRaw(allTrades);
        // Internal-only "skip:*" records (loss streak filters, cycle/preset limits, cooldown)
        // and rejected trades are hidden from UI to keep tables clean.
        setTrades(allTrades.filter((tr: Trade) => 
          !String(tr.reject_reason || "").startsWith("skip:") && 
          tr.status !== "rejected"
        ));
      } else {
        // Раньше это молча проглатывалось, и вкладка Trades выглядела пустой
        // при живом API — теперь причина видна в консоли браузера.
        console.error("[dashboard] не удалось загрузить /trades", t.reason);
      }
      if (s.status === "fulfilled") setStats(Array.isArray(s.value) ? s.value : []);
      else console.error("[dashboard] не удалось загрузить /trades/stats", s.reason);
      if (rev.status === "fulfilled") {
        const rows = Array.isArray(rev.value?.trades) ? rev.value.trades : [];
        setReverseCounts(countReverses(rows));
      }
      // Открытые сделки — точный счёт с сервера (COUNT WHERE is_open=1),
      // а не из страницы trades по 1000 записей, иначе при росте таблицы
      // выше 1000 строк счёт занижается.
      try {
        const oc = await fetchOpenTradesCount();
        setAccount(prev => ({ ...prev, open_trades: Number(oc.count) }));
      } catch {
        // игнорируем — картока покажет 0 до следующего рефреша
      }

      // Внутренний счёт — загружаем автоматически (без отдельного логина)
      try {
        setInternalLoading(true);
        const me = await internalMe();
        setInternalAccount(me.account);
        setInternalTransactions(me.transactions);
        setInternalError(null);
      } catch (e: any) {
        setInternalError(e.message || "Не удалось загрузить внутренний счёт");
        setInternalAccount(null);
        setInternalTransactions([]);
      } finally {
        setInternalLoading(false);
      }

      setLastRefresh(new Date());
    } catch {
      // API not available yet
    } finally {
      setLoading(false);
    }
  }, [selectedSymbol]);

  const loadInternal = useCallback(async () => {
    try {
      setInternalLoading(true);
      const me = await internalMe();
      setInternalAccount(me.account);
      setInternalTransactions(me.transactions);
      setInternalError(null);
    } catch (e: any) {
      setInternalError(e.message || "Не удалось загрузить внутренний счёт");
      setInternalAccount(null);
      setInternalTransactions([]);
    } finally {
      setInternalLoading(false);
    }
  }, []);

  const loadGiftSetting = useCallback(async () => {
    try {
      const res = await registrationSettings();
      setGiftAmount(String(res.default_gift_usd));
    } catch {
      //registration service недоступен
    }
  }, []);

  const handleSaveGift = useCallback(async () => {
    const amount = Number(String(giftAmount).replace(",", "."));
    if (!Number.isFinite(amount) || amount < 0) {
      setRegError("Подарок должен быть числом ≥ 0");
      return;
    }
    try {
      setGiftBusy(true);
      setRegError(null);
      const res = await registrationSetGift(amount);
      setGiftAmount(String(res.default_gift_usd));
      setNotice(`Подарок при регистрации: ${fmt(res.default_gift_usd, 2)} USD`);
    } catch (e: any) {
      setRegError(e.message || "Не удалось сохранить подарок");
    } finally {
      setGiftBusy(false);
    }
  }, [giftAmount]);

  useEffect(() => {
    load();
    const id = setInterval(load, 15_000);
    return () => clearInterval(id);
  }, [load]);

  // ── Рекомендательные ATR/EMA20 ────────────────────────────────────────────
  // Считаются на API-сервере по klines Binance с кэшем ~2 мин. Всегда по 4h
  // свечам (независимо от рабочего таймфрейма бота), чтобы рекомендации были
  // сопоставимы между символами. Это только отображение: торговая логика
  // ботов не меняется.
  const indicatorKey = useMemo(() => {
    const pairs = bots.map((b) => `${b.symbol}:4h`);
    return [...new Set(pairs)].sort().join("|");
  }, [bots]);

  useEffect(() => {
    if (!bots.length) {
      setIndicators({});
      setIndicatorsLoading(false);
      return;
    }
    let cancelled = false;
    const fetchAll = async () => {
      setIndicatorsLoading(true);
      // Индикаторы для рекомендаций считаются на 4h свечах для всех символов.
      const tf = "4h";
      const symbols = bots.map((b) => b.symbol);
      const results = await Promise.all(
        [tf].map((t) =>
          fetchIndicators(symbols, t).catch(() => null)
        )
      );
      if (cancelled) return;
      const next: Record<string, MarketIndicator> = {};
      for (const r of results) {
        for (const ind of r?.indicators ?? []) next[ind.symbol] = ind;
      }
      setIndicators(next);
      setIndicatorsLoading(false);
    };
    void fetchAll();
    const id = setInterval(fetchAll, 60_000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
    // Зависимость — только состав symbol/timeframe, а не каждый 15-секундный
    // refresh ботов: иначе интервал пересоздавался бы постоянно.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [indicatorKey]);

  // ── Пользователи, зарегистрированные через Telegram ──────────────────────
  const loadUsers = useCallback(async () => {
    try {
      setRegLoading(true);
      const [usersRes, statsRes] = await Promise.all([registrationUsers(), registrationStats()]);
      setRegUsers(usersRes.users || []);
      setRegStats(statsRes);
      setRegError(null);
    } catch (e: any) {
      setRegError(e.message || "Не удалось загрузить список пользователей");
    } finally {
      setRegLoading(false);
    }
  }, []);

  useEffect(() => {
    loadUsers();
    loadGiftSetting();
    const id = setInterval(() => {
      loadUsers();
      loadGiftSetting();
    }, 60_000);
    return () => clearInterval(id);
  }, [loadUsers, loadGiftSetting]);

  const openClient = useCallback(async (u: RegisteredUser) => {
    if (!u.client_id) {
      setRegError("У пользователя нет привязанного клиентского счёта");
      return;
    }
    try {
      setClientBusy(true);
      setRegError(null);
      const [detail, pos] = await Promise.all([
        internalClientDetail(u.client_id),
        fetchPositions({ clientId: u.client_id, limit: 50 }),
      ]);
      setClientDetail(detail);
      setClientPositions(pos.positions || []);
      setExpandedPosition(null);
      setClientDetailUser(u);
      setClientBalanceInput(String(detail.account.balance_usd));
      setClientBalanceReason("");
      setApiKeyInput("");
      setApiSecretInput("");
      setKeyLabel("");
    } catch (e: any) {
      setRegError(e.message || "Не удалось открыть карточку клиента");
    } finally {
      setClientBusy(false);
    }
  }, []);

  const handleSaveClientBalance = useCallback(async () => {
    if (!clientDetail) return;
    const amount = Number(String(clientBalanceInput).replace(",", "."));
    if (!Number.isFinite(amount)) {
      setRegError("Введите корректный баланс");
      return;
    }
    try {
      setClientBusy(true);
      setRegError(null);
      await internalSetBalance(clientDetail.client.id, amount, clientBalanceReason.trim() || undefined);
      const detail = await internalClientDetail(clientDetail.client.id);
      setClientDetail(detail);
      setClientBalanceInput(String(detail.account.balance_usd));
      setClientBalanceReason("");
      setNotice(`Баланс клиента #${detail.client.id}: ${fmt(detail.account.balance_usd, 2)} USD`);
      await Promise.all([loadInternal(), loadUsers()]);
    } catch (e: any) {
      setRegError(e.message || "Не удалось изменить баланс");
    } finally {
      setClientBusy(false);
    }
  }, [clientDetail, clientBalanceInput, clientBalanceReason, loadInternal, loadUsers]);

  const handleSaveKeys = useCallback(async () => {
    if (!clientDetail) return;
    if (!apiKeyInput.trim() || !apiSecretInput.trim()) {
      setRegError("Введите API key и API secret");
      return;
    }
    try {
      setClientBusy(true);
      setRegError(null);
      const res = await internalSaveKeys(
        clientDetail.client.id,
        apiKeyInput.trim(),
        apiSecretInput.trim(),
        keyLabel.trim() || undefined,
        true,
      );
      const detail = await internalClientDetail(clientDetail.client.id);
      setClientDetail(detail);
      setApiKeyInput("");
      setApiSecretInput("");
      setNotice(`Ключ Binance клиента #${clientDetail.client.id} сохранён: ${res.mask}`);
    } catch (e: any) {
      setRegError(e.message || "Не удалось сохранить ключи");
    } finally {
      setClientBusy(false);
    }
  }, [clientDetail, apiKeyInput, apiSecretInput, keyLabel]);

  const handleDeleteKeys = useCallback(async () => {
    if (!clientDetail) return;
    if (!window.confirm("Удалить ключи Binance этого клиента? Его боты вернутся к общему ключу из окружения.")) return;
    try {
      setClientBusy(true);
      setRegError(null);
      await internalDeleteKeys(clientDetail.client.id);
      const detail = await internalClientDetail(clientDetail.client.id);
      setClientDetail(detail);
      setNotice("Ключи Binance удалены");
    } catch (e: any) {
      setRegError(e.message || "Не удалось удалить ключи");
    } finally {
      setClientBusy(false);
    }
  }, [clientDetail]);

  const handleRegToggleStatus = useCallback(async (u: RegisteredUser) => {
    const next = u.status === "blocked" ? "active" : "blocked";
    try {
      setRegBusy(u.id);
      await registrationSetStatus(u.id, next);
      await loadUsers();
    } catch (e: any) {
      setRegError(e.message || "Не удалось изменить статус");
    } finally {
      setRegBusy(null);
    }
  }, [loadUsers]);

  const handleRegDelete = useCallback(async (u: RegisteredUser) => {
    const label = [u.first_name, u.last_name].filter(Boolean).join(" ") || u.email;
    if (!window.confirm(`Удалить пользователя ${label}? Его счёт и записи будут удалены безвозвратно.`)) {
      return;
    }
    try {
      setRegBusy(u.id);
      setRegError(null);
      await registrationDeleteUser(u.id);
      setNotice(`Пользователь ${label} удалён`);
      await loadUsers();
    } catch (e: any) {
      setRegError(e.message || "Не удалось удалить пользователя");
    } finally {
      setRegBusy(null);
    }
  }, [loadUsers]);

  const [toggling, setToggling] = useState<string | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [apiUp, setApiUp] = useState(true);

  // Массовое задание маржи (position_size_pct) доступно и в testnet, и в live;
  // персональная настройка каждого бота остаётся во вкладке LIVE.
  // Перезапуск после применения по умолчанию включён только в testnet: в live
  // это отдельное осознанное действие (иначе Apply дёргал бы все процессы).
  const [sizePctAll, setSizePctAll] = useState("");
  const [applyingSize, setApplyingSize] = useState(false);
  const [restartAfterApply, setRestartAfterApply] = useState(!IS_LIVE);
  const [restarting, setRestarting] = useState(false);

  // Position limits (testnet only): apply to all bots
  const [expiredMinutesAll, setExpiredMinutesAll] = useState("");
  const [slotReleaseAll, setSlotReleaseAll] = useState("");
  const [totalLossPctAll, setTotalLossPctAll] = useState("");
  const [applyingLimits, setApplyingLimits] = useState(false);

  // Computed display values for "Apply to all" inputs — show most common value among bots
  const getCommonValue = <T,>(bots: Bot[], key: keyof Bot, fallback: T): T => {
    const values = bots.map(b => b[key]).filter((v): v is T => v != null);
    if (values.length === 0) return fallback;
    const counts = new Map<T, number>();
    for (const v of values) counts.set(v, (counts.get(v) ?? 0) + 1);
    return [...counts.entries()].sort((a, b) => b[1] - a[1])[0][0];
  };

  const displayExpiredMinutes = getCommonValue(bots, "expired_after_minutes", 120);
  const displaySlotReleaseMinutes = getCommonValue(bots, "slot_release_minutes", 360);
  const displayTotalLossPct = getCommonValue(bots, "total_loss_pct", 10);
  const displaySizePct = getCommonValue(bots, "position_size_pct", 1);

  useEffect(() => {
    healthz().then(setApiUp);
    const id = setInterval(() => healthz().then(setApiUp), 5000);
    return () => clearInterval(id);
  }, []);

  const handleSync = async () => {
    setSyncing(true);
    try {
      const result = await syncBinance();
      alert(`Synced ${result.synced} trades from Binance`);
      await load();
    } catch (e) {
      alert('Sync failed');
    } finally {
      setSyncing(false);
    }
  };

  const handleToggle = async (bot: Bot) => {
    if (toggling) {
      setNotice(`Дождитесь завершения действия по ${toggling}`);
      return;
    }
    const starting = !bot.is_running;
    setToggling(bot.symbol);
    setNotice(null);
    try {
      // API отвечает 200 даже когда не смог: {success:false, message:...}
      // (например, бот уже не найден по PID). Без проверки Stop выглядел бы
      // как «ничего не произошло» — показываем причину.
      const res = starting ? await startBot(bot.symbol) : await stopBot(bot.symbol);
      if (res && res.success === false) {
        setNotice(`${bot.symbol}: ${res.message ?? "действие не выполнено"}`);
      } else {
        // Оптимистично переключаем карточку: спиннер не должен ждать полного
        // refresh (4 запроса), иначе на медленном канале он «крутится вечно»
        // при том, что бот уже запущен/остановлен.
        setBots(prev => prev.map(b => b.symbol === bot.symbol
          ? (starting
              ? { ...b, is_running: true, stop_requested: false, stop_reason: null }
              : { ...b, stop_requested: true })
          : b));
      }
    } catch (e) {
      setNotice(`${bot.symbol}: ${String(e)}`);
    } finally {
      setToggling(null);
    }
    // Полные данные (heartbeat, позиция, ошибки бота) подтягиваем в фоне.
    await new Promise(r => setTimeout(r, 700));
    void load();
  };

  const handleKill = async (bot: Bot) => {
    if (!confirm(
      `Жёстко убить процесс ${bot.symbol}?\n\n` +
      `Позиция и ордера на бирже останутся — управляй ими вручную или через kill-switch.`
    )) return;
    if (toggling) return;
    setToggling(bot.symbol);
    try {
      await killBot(bot.symbol);
      await new Promise(r => setTimeout(r, 1000));
      await load();
    } finally {
      setToggling(null);
    }
  };

  const handleSaveConfig = async (symbol: string, cfg: Record<string, unknown>) => {
    try {
      await updateConfig(symbol, cfg);
      await new Promise(r => setTimeout(r, 500));
      await load();
    } catch (e) {
      alert(`Save failed: ${e}`);
    }
  };

  /**
   * Перезапуск всех ботов окружения средствами самого API: stop-all, затем
   * ожидание фактической остановки и Start каждому. Раньше это делал внешний
   * скрипт restart_bots.sh через SSH — но дашборд и боты живут на одной VM,
   * так что достаточно обратиться к API напрямую. Контейнер api-server при
   * этом не перезапускается, поэтому открытые позиции переживают перезапуск:
   * боты восстанавливают их из state-файлов.
   */
  const restartAllBots = async () => {
    // Перезапускаем ТОЛЬКО реально запущенных ботов и НЕ трогаем arm.
    // Раньше сюда передавался список всех карточек, и кнопка в live поднимала
    // 35 намеренно остановленных ботов на реальные деньги, а перед стартом ещё
    // и армила каждого. Arm живёт в БД и переживает перезапуск сам.
    const before = await fetchBots();
    const symbols = Array.isArray(before) ? before.filter((b: Bot) => b.is_running).map((b: Bot) => b.symbol) : [];
    if (symbols.length === 0) {
      setNotice("Нет запущенных ботов — перезапускать нечего.");
      return { started: 0, failed: [] as string[] };
    }

    setNotice(`Перезапуск: останавливаю ${symbols.length} ботов...`);
    await stopAllBots();

    // Сигнал остановки не значит, что процесс уже мёртв: ждём, пока API
    // перестанет видеть их запущенными.
    for (let i = 0; i < 20; i++) {
      await new Promise(r => setTimeout(r, 1000));
      const fresh = await fetchBots();
      if (!Array.isArray(fresh) || !fresh.some((b: Bot) => b.is_running)) break;
      if (i === 19) setNotice("Не все боты остановились — всё равно запускаю заново.");
    }

    let started = 0;
    const failed: string[] = [];
    for (let i = 0; i < symbols.length; i++) {
      const symbol = symbols[i];
      try {
        await startBot(symbol);
        started++;
      } catch {
        failed.push(symbol);
      }
      if (i % 5 === 4) setNotice(`Перезапуск: запущено ${i + 1}/${symbols.length}...`);
    }
    return { started, failed };
  };

  /** Перезапуск всех ЗАПУЩЕННЫХ ботов без изменения настроек (кнопка в шапке). */
  const handleRestartAll = async () => {
    const running = bots.filter(b => b.is_running);
    if (running.length === 0) {
      setNotice("Нет запущенных ботов — перезапускать нечего.");
      return;
    }
    const openCount = bots.filter(b => b.position).length;
    if (!confirm(
      `Перезапустить ${running.length} запущенных ботов?${IS_LIVE ? " (LIVE, реальные деньги)" : ""}\n\n` +
      `Остановленные боты запущены не будут. Настройки, включая Arm, не меняются.\n\n` +
      `Открытых позиций: ${openCount}. Они сохранятся — биржевые SL/TP остаются, ` +
      "а боты восстановят позиции из state-файлов. Примерно минуту позициями " +
      "не управляет никто."
    )) return;
    setRestarting(true);
    setNotice(null);
    try {
      const { started, failed } = await restartAllBots();
      setRestarting(false);
      setNotice(
        failed.length
          ? `Перезапуск: запущено ${started}/${running.length}. Ошибка: ${failed.join(", ")}`
          : `Перезапуск завершён: ${started}/${running.length} ботов работают.`
      );
      await load();
    } catch (e) {
      setRestarting(false);
      setNotice(`Ошибка перезапуска: ${String(e)}`);
    }
  };

  /**
   * Задать маржу (position_size_pct) сразу ВСЕМ ботам окружения — и testnet,
   * и live. Маржа = % от СВОБОДНОГО депозита (availableBalance), позиция =
   * маржа × плечо.
   *
   * position_size_usd явно сбрасываем в 0: в боте он имеет приоритет над
   * процентом, поэтому без сброса массовое значение не применилось бы к
   * ботам с персональной USD-маржой.
   *
   * Важно: боты перечитывают config_*.yaml на ходу (hot reload: watcher раз в
   * 5 с и перед каждым входом), поэтому запущенные процессы подхватывают новое
   * значение без рестарта. Галочка «перезапустить сейчас» нужна только для
   * ботов, запущенных со старым кодом, или если требуется структурное поле.
   */
  const handleApplySizeToAll = async () => {
    const raw = sizePctAll.trim().replace(",", ".");
    const pct = Number(raw);
    if (!raw || !Number.isFinite(pct) || pct <= 0 || pct > 100) {
      setNotice("Укажите корректный процент (например 0.4 или 1.5).");
      return;
    }
    const targets = bots.map(b => b.symbol);
    if (targets.length === 0) {
      setNotice("Нет ботов для обновления.");
      return;
    }
    const doRestart = restartAfterApply;
    if (!confirm(
      `Задать маржу ${pct}% от свободного депозита сразу ${targets.length} ботам?\n\n` +
      "Маржа = availableBalance × " + pct + "%, позиция = маржа × плечо.\n" +
      "Персональная маржа в USD у этих ботов будет сброшена в 0 (иначе она " +
      "имеет приоритет над процентом).\n\n" +
      "Изменение запишется в БД и в config_*.yaml и сразу отобразится у всех " +
      "ботов во вкладке LIVE. Запущенные боты подхватят его автоматически " +
      "(hot reload: watcher раз в 5 с или перед следующим входом). Уже открытые " +
      "позиции и их reverse-цепочки продолжат дорабатываться на прежнем " +
      "размере — новый применится только к следующим входам." +
      (doRestart
        ? `\n\nДополнительно будут перезапущены запущенные боты (${targets.length} всего, перезапустятся только работающие); остановленные останутся остановленными.`
        : "\n\nРестарт не требуется: значение подхватится на ходу.")
    )) return;

    setApplyingSize(true);
    setNotice(null);
    const failed: string[] = [];
    // Небольшими параллельными волнами: каждый вызов поднимает python-процесс
    // для записи YAML, поэтому 40 запросов разом устроят мини-DDoS.
    const CONCURRENCY = 4;
    for (let i = 0; i < targets.length; i += CONCURRENCY) {
      const chunk = targets.slice(i, i + CONCURRENCY);
      await Promise.all(chunk.map(async (symbol) => {
        try {
          // position_size_usd: 0 — снимаем персональную USD-маржу, иначе она
          // перебивает процент в order_manager.
          await updateConfig(symbol, { position_size_pct: pct, position_size_usd: 0 });
        } catch {
          failed.push(symbol);
        }
      }));
      setNotice(`Применяю… ${Math.min(i + CONCURRENCY, targets.length)}/${targets.length}`);
    }

    let restartInfo = "";
    if (doRestart) {
      // restartAllBots сам перезапускает только запущенных, поэтому
      // «маржа применена всем, перезапущены те, кто работал» — иначе Apply
      // поднял бы и намеренно остановленных ботов.
      const { started, failed: failedStart } = await restartAllBots();
      restartInfo = ` Перезапущено: ${started}.`;
      failed.push(...failedStart);
    }

    setApplyingSize(false);
    setSizePctAll("");
    setNotice(
      (failed.length
        ? `Готово с ошибками: обновлено ${targets.length - failed.length} из ${targets.length}. Проблемные: ${failed.join(", ")}.`
        : `Готово: маржа ${pct}% от свободного депозита задана всем ${targets.length} ботам.`) +
      (doRestart ? "" : " Боты подхватят значение на ходу (≤5 с).") +
      restartInfo
    );
    await load();
  };

  /**
   * Задать время протухания (expired_after_minutes) сразу ВСЕМ ботам.
   */
  const handleApplyExpiredMinutesToAll = async () => {
    const raw = expiredMinutesAll.trim().replace(",", ".");
    const minutes = Number(raw);
    if (!raw || !Number.isFinite(minutes) || minutes < 0 || minutes > 10080) { // max 1 week
      setNotice("Укажите корректное время в минутах (0 = выкл, например 120 для 2 часов).");
      return;
    }
    const targets = bots.map(b => b.symbol);
    if (targets.length === 0) {
      setNotice("Нет ботов для обновления.");
      return;
    }
    if (!confirm(
      `Задать время протухания ${minutes} мин сразу ${targets.length} ботам?\n\n` +
      "Позиция старше этого времени не занимает слот max_positions.\n\n" +
      "Изменение запишется в БД и в config_*.yaml. Применится к новым позициям."
    )) return;

    setApplyingLimits(true);
    setNotice(null);
    const failed: string[] = [];
    const CONCURRENCY = 4;
    for (let i = 0; i < targets.length; i += CONCURRENCY) {
      const chunk = targets.slice(i, i + CONCURRENCY);
      await Promise.all(chunk.map(async (symbol) => {
        try {
          await updateConfig(symbol, { expired_after_minutes: minutes });
        } catch {
          failed.push(symbol);
        }
      }));
      setNotice(`Применяю… ${Math.min(i + CONCURRENCY, targets.length)}/${targets.length}`);
    }
    setApplyingLimits(false);
    setExpiredMinutesAll("");
    setNotice(
      failed.length
        ? `Готово с ошибками: обновлено ${targets.length - failed.length} из ${targets.length}. Проблемные: ${failed.join(", ")}.`
        : `Готово: время протухания ${minutes} мин задано всем ${targets.length} ботам.`
    );
    await load();
  };

  

  /**
   * Задать числовое риск-поле сразу ВСЕМ ботам.
   * Используется для slot_release_minutes / total_loss_pct.
   */
  const applyRiskFieldToAll = async (
    field: "slot_release_minutes" | "total_loss_pct",
    rawInput: string,
    opts: { min: number; max: number; label: string; hint: string; unit: string },
  ) => {
    const raw = rawInput.trim().replace(",", ".");
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < opts.min || value > opts.max) {
      setNotice(`Укажите корректное значение «${opts.label}» (${opts.min}–${opts.max} ${opts.unit}).`);
      return;
    }
    const targets = bots.map(b => b.symbol);
    if (targets.length === 0) {
      setNotice("Нет ботов для обновления.");
      return;
    }
    if (!confirm(
      `Задать «${opts.label}» = ${value} ${opts.unit} сразу ${targets.length} ботам?\n\n` +
      `${opts.hint}\n\nИзменение запишется в БД и в config_*.yaml. Применится к новым позициям.`
    )) return;

    setApplyingLimits(true);
    setNotice(null);
    const failed: string[] = [];
    const CONCURRENCY = 4;
    for (let i = 0; i < targets.length; i += CONCURRENCY) {
      const chunk = targets.slice(i, i + CONCURRENCY);
      await Promise.all(chunk.map(async (symbol) => {
        try {
          await updateConfig(symbol, { [field]: value });
        } catch {
          failed.push(symbol);
        }
      }));
      setNotice(`Применяю… ${Math.min(i + CONCURRENCY, targets.length)}/${targets.length}`);
    }
    setApplyingLimits(false);
    if (field === "slot_release_minutes") setSlotReleaseAll("");
    if (field === "total_loss_pct") setTotalLossPctAll("");
    setNotice(
      failed.length
        ? `Готово с ошибками: обновлено ${targets.length - failed.length} из ${targets.length}. Проблемные: ${failed.join(", ")}.`
        : `Готово: «${opts.label}» = ${value} ${opts.unit} задано всем ${targets.length} ботам.`
    );
    await load();
  };

  const handleCloseAllReset = async () => {
    if (!confirm(
      "Close ALL open positions (real + rejected), reset open-position counter and " +
      "loss-streak counter, and stop all bots?\n\n" +
      "Open positions will be marked closed (exit_reason=manual_reset) and bots will be stopped & reset."
    )) return;
    try {
      const r = await closeAllAndReset();
      alert(r.message || "All closed & reset");
      await load();
    } catch (e) {
      alert("Failed to close & reset: " + String(e));
    }
  };

  const handleDeleteBot = async (symbol: string) => {
    if (!confirm("Delete " + symbol + " permanently?")) return;
    try {
      await deleteBot(symbol);
      const freshBots = await fetchBots();
      setBots(freshBots);
    } catch {}
  };

  const handleExportCSV = () => {
    try {
      const headers = [
        "ID", "Symbol", "Direction", "Entry Price", "Exit Price",
        "Quantity", "PnL", "Exit Reason", "Entry Time", "Exit Time", "Mode",
        "Preset", "Manual Order"
      ];
      const rows = filteredTrades.map(t => [
        t.id, t.symbol, t.direction, t.entry_price,
        t.exit_price || "", t.qty, t.pnl || "",
        t.exit_reason || "", t.entry_time, t.exit_time || "", t.mode,
        t.preset || "",
        String(t.preset ?? "").trim().toLowerCase() === "manual" ? "YES" : "NO"
      ]);
      const csv = [
        headers.join(","),
        ...rows.map(row => row.map(cell =>
          typeof cell === 'string' && cell.includes(',') ? `"${cell}"` : cell
        ).join(","))
      ].join("\n");
      const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      const suffix = selectedSymbol === "all" ? "all" : selectedSymbol;
      a.download = `trades-export-${suffix}-${new Date().toISOString().split('T')[0]}.csv`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.URL.revokeObjectURL(url);
    } catch (error) {
      alert('Failed to export trades. Please try again.');
    }
  };

  // Callback для переноса параметров из оптимизатора в бэктест
  const handleApplyToBacktest = (params: BacktestParams) => {
    const newConfig: BotConfig = {
      ...DEFAULT_CONFIG,
      ema_fast: params.ema_fast,
      ema_slow: params.ema_slow,
      sl_pct: params.sl_pct,
      tp1_pct: params.tp1_pct,
      tp2_pct: params.tp2_pct,
      volume_multiplier: params.volume_multiplier,
      tp1_close_pct: params.tp1_close_pct,
      risk_pct: params.risk_pct ?? DEFAULT_CONFIG.risk_pct,
      htf_enabled: params.htf_enabled ?? DEFAULT_CONFIG.htf_enabled,
      htf_ema_fast: params.htf_ema_fast ?? DEFAULT_CONFIG.htf_ema_fast,
      htf_ema_slow: params.htf_ema_slow ?? DEFAULT_CONFIG.htf_ema_slow,
    };
    setBtSymbol(params.symbol);
    setBtConfig(newConfig);
    setBtStartDate(params.start);
    setBtEndDate(params.end);
    setBtResetKey(k => k + 1);
  };

  const handleApplyBacktestToBot = async () => {
    const sym = btSymbol.toUpperCase();
    const htfStatus = btConfig.htf_enabled ? "ON" : "OFF";
    const params = [
      `ema_fast=${btConfig.ema_fast}`,
      `ema_slow=${btConfig.ema_slow}`,
      `sl_pct=${btConfig.sl_pct}`,
      `tp1_pct=${btConfig.tp1_pct}`,
      `tp2_pct=${btConfig.tp2_pct}`,
      `volume_multiplier=${btConfig.volume_multiplier}`,
      `tp1_close_pct=${btConfig.tp1_close_pct}`,
      `risk_pct=${btConfig.risk_pct}`,
      `htf=${htfStatus}`,
    ].join(", ");
    if (!confirm(`Apply current backtest parameters to ${sym} config?\n\n${params}`)) return;
    try {
      const res = await updateConfig(sym, {
        ema_fast: btConfig.ema_fast,
        ema_slow: btConfig.ema_slow,
        sl_pct: btConfig.sl_pct,
        tp1_pct: btConfig.tp1_pct,
        tp2_pct: btConfig.tp2_pct,
        volume_multiplier: btConfig.volume_multiplier,
        tp1_close_pct: btConfig.tp1_close_pct,
        risk_pct: btConfig.risk_pct,
        htf_enabled: btConfig.htf_enabled,
        htf_ema_fast: btConfig.htf_ema_fast,
        htf_ema_slow: btConfig.htf_ema_slow,
      });
      if (res.error) {
        alert("Error: " + res.error);
      } else {
        alert(`${sym} config updated. Use "Stop All & Reload" then restart the bot.`);
      }
    } catch (e) {
      alert("Failed to update config: " + String(e));
    }
  };

  const handleRunBacktest = async () => {
    setBtRunning(true);
    setBtError(null);
    setBtResult(null);
    try {
      const res = await runBacktest(btSymbol.toUpperCase(), {
        start: btStartDate,
        end: btEndDate,
        config: btConfig,
      });
      if (res.error) {
        setBtError(res.error);
      } else {
        setBtResult(res);
      }
    } catch (e) {
      setBtError("Failed to run backtest");
    } finally {
      setBtRunning(false);
    }
  };

  const updateBtConfig = (key: keyof BotConfig, value: number | string | boolean) => {
    setBtConfig({ ...btConfig, [key]: value });
  };

  return (
    <div className={IS_LIVE
      ? "min-h-screen overflow-x-hidden bg-red-950 text-red-50 p-3 sm:p-4 md:p-6"
      : "min-h-screen overflow-x-hidden bg-zinc-950 text-white p-3 sm:p-4 md:p-6"}>
      {/* Global fleet mode: Ручной / Авто (per-env: LIVE и TESTNET независимы) */}
      <div className={`mb-5 overflow-hidden rounded-2xl border shadow-xl ${
        IS_LIVE
          ? "border-red-800/70 bg-gradient-to-br from-red-950 via-red-950/70 to-zinc-950"
          : "border-zinc-700 bg-gradient-to-br from-zinc-900 via-zinc-900/80 to-zinc-950"
      }`}>
        <div className="flex flex-col gap-4 p-4 sm:p-5 lg:flex-row lg:items-center lg:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 text-[11px] font-semibold uppercase tracking-[0.2em] text-zinc-400">
              <ShieldCheck className="h-3.5 w-3.5" />
              Режим флота
              <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold tracking-wider ${
                IS_LIVE ? "bg-red-600 text-white" : "bg-sky-600/80 text-white"
              }`}>{IS_LIVE ? "LIVE" : "TESTNET"}</span>
            </div>
            <div className="mt-1 text-lg font-bold text-white sm:text-xl">
              {fleetMode?.mode === "auto"
                ? "Авто: тренд управляет флотом"
                : fleetMode?.mode === "manual"
                  ? "Ручной: только разовые ручные входы"
                  : "Полуавтоматический: обычные входы ботов"}
            </div>
            <p className="mt-0.5 max-w-2xl text-xs text-zinc-400 sm:text-sm">
              {fleetMode?.mode === "auto"
                ? "Бот запускается при сильном тренде 4h (STRONG_UP/STRONG_DOWN, |score| ≥ 50, strength ≥ 40, reversal < 60). Работающий бот мягко останавливается при FLAT/NO_TRADE/WATCH_REVERSAL, |score| < 20 или reversal ≥ 60. При устаревшем или недоступном снимке старты и стопы пропускаются, открытые позиции восстанавливаются."
                : fleetMode?.mode === "manual"
                  ? "Автоматические входы ботов по сигналам и relay-входы отключены. Вход возможен только явной разовой заявкой из диалога по клику на символ (карточка бота, «Рекомендации», таблица сделок). TP1 закрывает 100% позиции, после закрытия вход не повторяется; после SL работает обычная reverse-цепочка, expiry и min-profit логика."
                  : "Прежний ручной режим: боты торгуют по своим сигналам, автоматика флота по trend-снимку не запускает и не останавливает ботов."}
            </p>
            <p className="mt-1 truncate text-[11px] text-zinc-500">
              {fleetMode?.last_tick_at
                ? `Последняя проверка: ${fmtKyivTime(fleetMode.last_tick_at)} (Киев)${
                    fleetMode.last_action ? ` · ${fleetMode.last_action}` : ""
                  }`
                : "Авто-проверка ещё не запускалась"}
            </p>
          </div>
          <div className="grid w-full grid-cols-1 gap-2 sm:grid-cols-3 sm:gap-3 lg:w-[700px]">
            <button
              type="button"
              onClick={() => void changeFleetMode("semi_auto")}
              disabled={fleetModeBusy || fleetMode?.mode === "semi_auto"}
              className={`flex flex-col items-start gap-1 rounded-xl border-2 p-3 text-left transition sm:p-4 ${
                fleetMode?.mode === "semi_auto" || !fleetMode
                  ? "border-sky-300 bg-sky-400 text-sky-950 shadow-lg"
                  : "border-zinc-700 bg-zinc-900/60 text-zinc-300 hover:border-sky-500 hover:bg-zinc-800"
              } ${fleetModeBusy ? "opacity-60" : ""}`}
            >
              <span className="flex items-center gap-2 text-sm font-bold sm:text-base">
                <ShieldCheck className="h-4 w-4 sm:h-5 sm:w-5" /> Полуавтоматический
              </span>
              <span className={`text-[11px] ${fleetMode?.mode === "semi_auto" || !fleetMode ? "text-sky-900" : "text-zinc-500"}`}>
                Сигналы бота · без авто
              </span>
            </button>
            <button
              type="button"
              onClick={() => void changeFleetMode("manual")}
              disabled={fleetModeBusy || fleetMode?.mode === "manual"}
              className={`flex flex-col items-start gap-1 rounded-xl border-2 p-3 text-left transition sm:p-4 ${
                fleetMode?.mode === "manual"
                  ? "border-white bg-white text-zinc-900 shadow-lg"
                  : "border-zinc-700 bg-zinc-900/60 text-zinc-300 hover:border-zinc-400 hover:bg-zinc-800"
              } ${fleetModeBusy ? "opacity-60" : ""}`}
            >
              <span className="flex items-center gap-2 text-sm font-bold sm:text-base">
                <Hand className="h-4 w-4 sm:h-5 sm:w-5" /> Ручной
              </span>
              <span className={`text-[11px] ${fleetMode?.mode === "manual" ? "text-zinc-600" : "text-zinc-500"}`}>
                Только разовые заявки
              </span>
            </button>
            <button
              type="button"
              onClick={() => void changeFleetMode("auto")}
              disabled={fleetModeBusy || fleetMode?.mode === "auto"}
              className={`flex flex-col items-start gap-1 rounded-xl border-2 p-3 text-left transition sm:p-4 ${
                fleetMode?.mode === "auto"
                  ? "border-emerald-400 bg-emerald-500 text-emerald-950 shadow-[0_0_35px_-6px_rgba(16,185,129,0.9)]"
                  : "border-emerald-800/70 bg-emerald-950/40 text-emerald-200 hover:border-emerald-500 hover:bg-emerald-900/50"
              } ${fleetModeBusy ? "opacity-60" : ""}`}
            >
              <span className="flex items-center gap-2 text-sm font-bold sm:text-base">
                <Zap className="h-4 w-4 sm:h-5 sm:w-5" /> Авто
              </span>
              <span className={`text-[11px] ${fleetMode?.mode === "auto" ? "text-emerald-900" : "text-emerald-400/80"}`}>
                Trend-модуль 4h
              </span>
            </button>
          </div>
        </div>
      </div>

      {/* Ручные ордера: все заявки ручного входа (включая лимитные),
          с кнопкой удаления. Лимитные дополнительно удаляются автоматически
          по правилам (цена/время). */}
      <div className="mb-5 overflow-hidden rounded-2xl border border-zinc-700 bg-zinc-900/80 shadow-xl">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800 px-3 py-2">
          <div className="text-sm font-semibold text-white">Ручные ордера</div>
          <span className="text-[11px] text-zinc-400">
            Лимитные ордера можно удалить здесь; они также удаляются автоматически (по цене или времени).
          </span>
        </div>
        <div className="max-h-72 overflow-auto">
          <table className="w-full text-sm">
            <thead className="sticky top-0 bg-zinc-900">
              <tr>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">ID</th>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">Символ</th>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">Side</th>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">Тип</th>
                <th className="px-3 py-2 text-right text-xs text-zinc-500">Лимит</th>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">Отмена</th>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">Статус</th>
                <th className="px-3 py-2 text-left text-xs text-zinc-500">Примечание</th>
                <th className="px-3 py-2 text-right text-xs text-zinc-500">Действие</th>
              </tr>
            </thead>
            <tbody>
              {manualOrders.map((o) => (
                <tr
                  key={o.id}
                  onClick={() => { setManualSymbol(o.symbol); setManualDialogPrefill(o); }}
                  className="cursor-pointer border-b border-zinc-800/50"
                  title="Открыть диалог ручного входа для символа"
                >
                  <td className="px-3 py-2 font-mono text-xs text-zinc-400">{o.id}</td>
                  <td className="px-3 py-2 text-xs text-zinc-300">{o.symbol}</td>
                  <td className="px-3 py-2 text-xs text-zinc-300">{o.side}</td>
                  <td className="px-3 py-2 text-xs text-zinc-300">{o.order_type === "limit" ? "limit" : "market"}</td>
                  <td className="px-3 py-2 text-right font-mono text-xs text-zinc-300">{o.order_type === "limit" && o.limit_price != null ? fmt(o.limit_price) : "—"}</td>
                  <td className="px-3 py-2 text-xs text-zinc-300">{manualOrderCancelCell(o)}</td>
                  <td className="px-3 py-2 text-xs text-zinc-300">
                    {o.status === "pending" ? "Ожидание" : o.status === "claimed" ? "Выполняется" : o.status === "done" ? "Готово" : o.status === "failed" ? "Не выполнен" : "Отменён"}
                  </td>
                  <td className="px-3 py-2 text-xs text-zinc-400">{o.note ?? "—"}</td>
                  <td className="px-3 py-2 text-right">
                    {(o.status === "pending" || o.status === "claimed") && (
                      <button
                        type="button"
                        onClick={(e) => { e.stopPropagation(); void cancelManualOrderById(o.id); }}
                        className="rounded border border-zinc-700 px-2 py-1 text-[11px] text-zinc-300 transition hover:bg-zinc-800"
                      >
                        Отменить
                      </button>
                    )}
                  </td>
                </tr>
              ))}
              {manualOrders.length === 0 && (
                <tr><td colSpan={9} className="px-3 py-4 text-center text-xs text-zinc-500">Ручные ордера нет</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Header */}
      <div className="mb-6 flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
<div>
           <h1 className="text-xl font-bold sm:text-2xl">
             Trading Bot Dashboard
             {IS_LIVE && (
               <span className="mt-1 block w-fit rounded bg-red-600 px-2 py-0.5 text-sm sm:mt-0 sm:ml-2 sm:inline-block sm:align-middle">LIVE REAL MONEY</span>
             )}
           </h1>
            <p className="text-zinc-400 text-sm mt-0.5">
              Last updated: {fmtKyivTime(lastRefresh.toISOString())} (Киев)
              <span className={`ml-2 inline-block w-2 h-2 rounded-full ${apiUp ? 'bg-green-400' : 'bg-red-500 animate-pulse'}`} title={apiUp ? "API connected" : "API disconnected"} />
            </p>
            {notice && (
              <p className="mt-1 rounded border border-red-800 bg-red-950/60 px-2 py-1 text-sm text-red-300">
                {notice}
              </p>
            )}

         </div>
        <div className="flex w-full flex-wrap items-center gap-2 md:w-auto md:justify-end">
          <Button
            variant="outline"
            size="sm"
            onClick={handleRestartAll}
            disabled={restarting || applyingSize}
            title="Перезапустить процессы ботов, чтобы они подхватили новый код или конфиги. Позиции не закрываются — боты восстановят их из state-файлов."
            className="border-zinc-700 text-zinc-300 hover:bg-zinc-800"
          >
            <RefreshCw className={`w-4 h-4 mr-2 ${restarting ? 'animate-spin' : ''}`} />
            {restarting ? 'Restarting...' : 'Restart bots'}
          </Button>
          <div className="flex w-full flex-wrap items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 sm:w-auto">
            <label
              className="text-xs text-zinc-400 whitespace-nowrap"
              title={
                "Маржа = % от СВОБОДНОГО депозита (availableBalance), позиция = маржа × плечо. " +
                "Задаёт значение сразу всем ботам и сбрасывает их персональную маржу в USD. " +
                "Применяется только к НОВЫМ позициям: уже открытая позиция и её reverse-цепочка " +
                "доторговываются на прежнем размере. Запущенные боты подхватывают значение " +
                "автоматически (hot reload, ≤5 с); рестарт нужен только для старого кода."
              }
            >
              {IS_LIVE ? "Маржа, % · всем" : "Позиция, % · всем ботам"}
            </label>
            <input
              type="number"
              step="0.1"
              min="0"
              placeholder={String(displaySizePct)}
              value={sizePctAll || String(displaySizePct)}
              onChange={e => setSizePctAll(e.target.value)}
              onKeyDown={e => { if (e.key === "Enter") void handleApplySizeToAll(); }}
              className="w-20 rounded border border-zinc-700 bg-zinc-800 px-2 py-1 text-sm text-zinc-100 focus:outline-none focus:ring-1 focus:ring-zinc-500"
            />
            <Button
              size="sm"
              variant="outline"
              onClick={handleApplySizeToAll}
              disabled={applyingSize}
              className="border-zinc-700 text-zinc-200 hover:bg-zinc-800"
            >
              {applyingSize ? "Working..." : "Apply"}
            </Button>
            <label
              className="flex items-center gap-1 text-xs text-zinc-400 whitespace-nowrap cursor-pointer"
              title="Обычно не требуется: боты перечитывают config_*.yaml на ходу. Нужно только для ботов, запущенных со старым кодом, или для структурных полей (плечо, таймфрейм)."
            >
              <input
                type="checkbox"
                checked={restartAfterApply}
                onChange={e => setRestartAfterApply(e.target.checked)}
                disabled={applyingSize}
                className="accent-zinc-400"
              />
              перезапустить сейчас
            </label>
          </div>
          {!IS_LIVE && (
            <div className="flex w-full flex-wrap items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 sm:w-auto">
              <label className="text-xs text-zinc-400 whitespace-nowrap" title="Время протухания позиции в минутах. Позиция старше этого времени не занимает слот max_positions. 0 = выкл. Применится к новым позициям.">
                Протухание, мин · всем
              </label>
              <input
                type="number"
                step="1"
                min="0"
                max="10080"
                placeholder={String(displayExpiredMinutes)}
                value={expiredMinutesAll || String(displayExpiredMinutes)}
                onChange={e => setExpiredMinutesAll(e.target.value)}
                onKeyDown={e => { if (e.key === "Enter") void handleApplyExpiredMinutesToAll(); }}
                className="w-20 rounded border border-zinc-700 bg-zinc-800 px-2 py-1 text-sm text-zinc-100 focus:outline-none focus:ring-1 focus:ring-zinc-500"
              />
              <Button
                size="sm"
                variant="outline"
                onClick={handleApplyExpiredMinutesToAll}
                disabled={applyingLimits}
                className="border-zinc-700 text-zinc-200 hover:bg-zinc-800"
              >
                {applyingLimits ? "Working..." : "Apply"}
              </Button>
            </div>
          )}
          <div className="flex w-full flex-wrap items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 sm:w-auto">
            <label className="text-xs text-zinc-400 whitespace-nowrap" title="Через сколько минут позиция перестаёт занимать слот max_positions. 0 = никогда. Позиция при этом НЕ закрывается: живёт до TP / минимального плюса / лимита убытка позиции.">
              Слот, мин · всем
            </label>
            <input
              type="number"
              step="1"
              min="0"
              max="10080"
              placeholder={String(displaySlotReleaseMinutes)}
              value={slotReleaseAll || String(displaySlotReleaseMinutes)}
              onChange={e => setSlotReleaseAll(e.target.value)}
              onKeyDown={e => { if (e.key === "Enter") {
                void applyRiskFieldToAll("slot_release_minutes", slotReleaseAll || String(displaySlotReleaseMinutes), {
                  min: 0, max: 10080, unit: "мин", label: "Слот, мин",
                  hint: "Позиция старше N минут перестаёт занимать слот max_positions, но продолжает жить и закрывается по TP / минимальному плюсу. 0 = никогда.",
                });
              } }}
              className="w-20 rounded border border-zinc-700 bg-zinc-800 px-2 py-1 text-sm text-zinc-100 focus:outline-none focus:ring-1 focus:ring-zinc-500"
            />
            <Button
              size="sm"
              variant="outline"
              onClick={() => void applyRiskFieldToAll("slot_release_minutes", slotReleaseAll || String(displaySlotReleaseMinutes), {
                min: 0, max: 10080, unit: "мин", label: "Слот, мин",
                hint: "Позиция старше N минут перестаёт занимать слот max_positions, но продолжает жить и закрывается по TP / минимальному плюсу. 0 = никогда.",
              })}
              disabled={applyingLimits}
              className="border-zinc-700 text-zinc-200 hover:bg-zinc-800"
            >
              {applyingLimits ? "Working..." : "Apply"}
            </Button>
          </div>
          <div className="flex w-full flex-wrap items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900 px-2 py-1 sm:w-auto">
            <label className="text-xs text-zinc-400 whitespace-nowrap" title="Дневной стоп: net за день (прибыль минус убыток) ≤ -N% баланса на начало дня по Киеву → боты останавливаются до следующего дня.">
              Дневной убыток, % · всем
            </label>
            <input
              type="number"
              step="0.1"
              min="0"
              max="100"
              placeholder={String(displayTotalLossPct)}
              value={totalLossPctAll || String(displayTotalLossPct)}
              onChange={e => setTotalLossPctAll(e.target.value)}
              onKeyDown={e => { if (e.key === "Enter") {
                void applyRiskFieldToAll("total_loss_pct", totalLossPctAll || String(displayTotalLossPct), {
                  min: 0, max: 100, unit: "%", label: "Дневной убыток, %",
                  hint: "Дневной стоп: если net за день (прибыль минус убыток, в реальном времени) ≤ -N% баланса на начало дня (Europe/Kyiv), боты останавливаются и позиции закрываются. На смене дня боты поднимаются автоматически. 0 = выкл.",
                });
              } }}
              className="w-16 rounded border border-zinc-700 bg-zinc-800 px-2 py-1 text-sm text-zinc-100 focus:outline-none focus:ring-1 focus:ring-zinc-500"
            />
            <Button
              size="sm"
              variant="outline"
              onClick={() => void applyRiskFieldToAll("total_loss_pct", totalLossPctAll || String(displayTotalLossPct), {
                min: 0, max: 100, unit: "%", label: "Дневной убыток, %",
                hint: "Дневной стоп: если net за день (прибыль минус убыток, в реальном времени) ≤ -N% баланса на начало дня (Europe/Kyiv), боты останавливаются и позиции закрываются. На смене дня боты поднимаются автоматически. 0 = выкл.",
              })}
              disabled={applyingLimits}
              className="border-zinc-700 text-zinc-200 hover:bg-zinc-800"
            >
              {applyingLimits ? "Working..." : "Apply"}
            </Button>
          </div>
          <Button variant="outline" size="sm" onClick={handleSync} disabled={syncing} className="border-zinc-700 text-zinc-300 hover:bg-zinc-800">
            <RefreshCw className={`w-4 h-4 mr-2 ${syncing ? 'animate-spin' : ''}`} />
            {syncing ? 'Syncing...' : 'Sync Binance'}
          </Button>
          <Button variant="outline" size="sm" onClick={load} className="border-zinc-700 text-zinc-300 hover:bg-zinc-800">
            <RefreshCw className="w-4 h-4 mr-2" />Refresh
          </Button>
<Button variant="destructive" size="sm" onClick={async () => {
             if (!confirm(
               "Stop ALL running bots and reload their configs from YAML?\n\n" +
               "This will SIGKILL every bot process of this environment. Local " +
               "position state files are KEPT, so a later Start restores the " +
               "position with its SL/TP and reverse-chain. Open positions stay " +
               "protected by exchange orders (SL/TP), but won't be tracked by " +
               "the bot until you restart it."
             )) return;
             const r = await refreshBots();
             alert(r.message || "All bots stopped, configs reloaded");
             await load();
         }} className="">
           <RefreshCw className="w-4 h-4 mr-2" />Stop All & Reload Configs

          </Button>
          <Button variant="outline" size="sm" onClick={handleCloseAllReset} className="border-yellow-700 text-yellow-300 hover:bg-yellow-900">
            <Square className="w-4 h-4 mr-2" />Close All & Reset
          </Button>
          <Button variant="destructive" size="sm" onClick={async () => {
            if (confirm('Delete ALL trades and recovery chains? This cannot be undone.')) {
              const r = await clearTrades();
              const rc = await clearRecoveryChains();
              alert(`Deleted: ${r.deleted} trades, ${rc.deleted} recovery chains. Restart bots manually.`);
              window.location.reload();
            }
          }} className="border-red-700 text-red-300 hover:bg-red-900">
            � Clear DB
          </Button>
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center h-64 text-zinc-400">
          <RefreshCw className="w-6 h-6 animate-spin mr-3" />Loading...
        </div>
      ) : (
        <div className="space-y-6">
          <StatsRow stats={stats} account={account} />

          <div>
            <h2 className="text-lg font-semibold mb-3 flex items-center gap-2">
              <Activity className="w-5 h-5 text-zinc-400" />Bots
            </h2>
            {bots.length === 0 ? (
              <Card className="border border-zinc-800 bg-zinc-900">
                <CardContent className="py-12 text-center text-zinc-500">
                  No bots configured. Add bots to the database to get started.
                </CardContent>
              </Card>
            ) : (
              <div className="grid grid-cols-1 gap-3 md:grid-cols-2 md:gap-4 xl:grid-cols-4">
                {bots.map((bot) => (
                   <BotCard key={bot.symbol} bot={bot} onToggle={() => handleToggle(bot)} onKill={() => handleKill(bot)} onSaveConfig={handleSaveConfig} isToggling={toggling === bot.symbol} onDelete={handleDeleteBot} trades={allTradesRaw} indicator={indicators[bot.symbol] ?? null} onOpenManual={setManualSymbol} />
                ))}
              </div>
            )}
          </div>

          <Tabs defaultValue="chart">
            {IS_LIVE && (
              <div className="mb-3 rounded-md border-2 border-red-600 bg-red-950/40 px-3 py-2 text-red-300">
                <span className="font-semibold">LIVE REAL MONEY</span>
                <span className="ml-2 text-xs">окружение live, API :5001 — интерфейс намеренно красный, чтобы не путать с тестнетом</span>
              </div>
            )}
            {/* Сводка reverse-цепочек — видна на любой вкладке */}
            <div className="mb-3 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 text-xs">
              <span className="font-semibold text-zinc-300">🔁 Reverse-цепочки</span>
              <span className="text-zinc-400">
                активных: <b className={reverseOpen.length ? "text-sky-300" : "text-zinc-300"}>{reverseOpen.length}</b>
              </span>
              {lastReverse ? (
                <span className="text-zinc-400">
                  последняя нога: <b className="text-zinc-200">{lastReverse.symbol}</b>{" "}
                  шаг {lastReverse.chain_depth ?? "—"} ·{" "}
                  <span className={String(lastReverse.exit_reason || "").startsWith("REVERSE") ? "text-amber-300" : "text-emerald-300"}>
                    {lastReverse.exit_reason || (lastReverse.is_open ? "открыта" : "—")}
                  </span>{" "}
                  · {fmt(lastReverse.pnl, 3)} USD · {fmtTime(lastReverse.exit_time || lastReverse.entry_time)}
                </span>
              ) : (
                <span className="text-zinc-500">пока ни одной цепочки</span>
              )}
            </div>
            <TabsList className="no-scrollbar flex h-9 w-full items-center justify-start gap-1 overflow-x-auto rounded-lg border border-zinc-800 bg-zinc-900 p-1">
              <TabsTrigger value="chart" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <TrendingUp className="w-4 h-4 mr-1.5" />PnL Chart
              </TabsTrigger>
              <TabsTrigger value="trades" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <BarChart2 className="w-4 h-4 mr-1.5" />Trades
              </TabsTrigger>
              <TabsTrigger value="stats" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <Settings className="w-4 h-4 mr-1.5" />Stats
              </TabsTrigger>
              <TabsTrigger value="backtest" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <History className="w-4 h-4 mr-1.5" />Backtest
              </TabsTrigger>
              <TabsTrigger value="optimizer" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <TrendingDown className="w-4 h-4 mr-1.5" />Optimizer
              </TabsTrigger>
              <TabsTrigger value="recovery" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <Link2 className="w-4 h-4 mr-1.5" />Recovery
              </TabsTrigger>
              {IS_LIVE && (
                <TabsTrigger value="live" className="shrink-0 px-2 text-xs data-[state=active]:bg-red-800 sm:px-3 sm:text-sm">
                  <AlertTriangle className="w-4 h-4 mr-1.5" />LIVE
                </TabsTrigger>
              )}
              <TabsTrigger value="internal" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <Wallet className="w-4 h-4 mr-1.5" />Internal
              </TabsTrigger>
              <TabsTrigger value="users" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <Users className="w-4 h-4 mr-1.5" />Пользователи
              </TabsTrigger>
              <TabsTrigger value="recommendations" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <Sparkles className="w-4 h-4 mr-1.5" />Рекомендации
              </TabsTrigger>
              <TabsTrigger value="trend" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <Activity className="w-4 h-4 mr-1.5" />Тренд
              </TabsTrigger>
              <TabsTrigger value="ops" className="shrink-0 px-2 text-xs data-[state=active]:bg-zinc-700 sm:px-3 sm:text-sm">
                <ShieldCheck className="w-4 h-4 mr-1.5" />Контроль
              </TabsTrigger>
            </TabsList>

            <TabsContent value="chart" className="mt-4">
              <Card className="border border-zinc-800 bg-zinc-900">
                <CardHeader className="pb-2">
                  <CardTitle className="text-base text-zinc-300">Cumulative PnL (all symbols)</CardTitle>
                </CardHeader>
                <CardContent>
                  <PnlChart trades={trades} />
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="trades" className="mt-4">
              <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                <select
                  value={selectedSymbol}
                  onChange={e => setSelectedSymbol(e.target.value)}
                  className="w-full rounded-md border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none focus:ring-1 focus:ring-zinc-500 sm:w-auto"
                >
                  <option value="all">All symbols</option>
                  {symbols.map(s => (
                    <option key={s} value={s}>{s}</option>
                  ))}
                </select>
                <select
                  value={selectedReason}
                  onChange={e => setSelectedReason(e.target.value)}
                  className="w-full rounded-md border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none focus:ring-1 focus:ring-zinc-500 sm:w-auto"
                  title="Фильтр по причине закрытия / открытым позициям"
                >
                  <option value="all">All reasons</option>
                  <option value="__open__">OPEN сейчас ({openTradesCount})</option>
                  {reasonOptions.map(r => (
                    <option key={r} value={r}>{r}</option>
                  ))}
                </select>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleExportCSV}
                  className="w-full justify-center border-zinc-700 text-zinc-300 hover:bg-zinc-800 sm:w-auto"
                >
                  <Download className="w-4 h-4 mr-2" />
                  Export CSV
                </Button>
              </div>
              <Card className="mb-3 border border-zinc-800 bg-zinc-900">
                <CardHeader className="pb-2">
                  <CardTitle className="text-sm text-zinc-300">
                    Reverse-цепочки — последние ноги (без логов)
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  {reverseRecent.length === 0 ? (
                    <p className="text-xs text-zinc-500">Цепочек ещё не было.</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-sm">
                        <thead>
                          <tr className="border-b border-zinc-800 text-xs text-zinc-500">
                            <th className="px-2 py-1 text-left">Время</th>
                            <th className="px-2 py-1 text-left">Пара</th>
                            <th className="px-2 py-1 text-left">Направление</th>
                            <th className="px-2 py-1 text-center">Шаг</th>
                            <th className="px-2 py-1 text-left">Что произошло</th>
                            <th className="px-2 py-1 text-right">PnL</th>
                          </tr>
                        </thead>
                        <tbody>
                          {reverseRecent.map(t => {
                            const reason = String(t.exit_reason || "");
                            const opened = t.is_open || reason === "";
                            return (
                              <tr key={t.id} className="border-b border-zinc-800/50">
                                <td className="px-2 py-1 text-xs text-zinc-400">{fmtTime(t.exit_time || t.entry_time)}</td>
                                <td className="px-2 py-1 text-xs text-zinc-200">{t.symbol}</td>
                                <td className="px-2 py-1 text-xs text-zinc-300">{t.direction}</td>
                                <td className="px-2 py-1 text-center text-xs text-zinc-200">{t.chain_depth ?? "—"}</td>
                                <td className="px-2 py-1 text-xs">
                                  {opened ? (
                                    <span className="text-sky-300">нога открыта, цепочка продолжается</span>
                                  ) : reason === "REVERSE_BE" || reason === "TP1" || reason === "TP2" ? (
                                    <span className="text-emerald-300">выход по TP — цикл закрыт</span>
                                  ) : reason === "REVERSE_BACKSTOP" ? (
                                    <span className="text-amber-300">backstop — цикл закрыт</span>
                                  ) : (
                                    <span className="text-zinc-400">{reason || "—"}</span>
                                  )}
                                </td>
                                <td className={`px-2 py-1 text-right text-xs font-mono ${(t.pnl ?? 0) >= 0 ? "text-emerald-300" : "text-red-300"}`}>
                                  {fmt(t.pnl, 3)}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </CardContent>
              </Card>
              <TradesTable trades={filteredTrades} bots={bots} onOpenManual={setManualSymbol} />
            </TabsContent>

            {IS_LIVE && (
              <TabsContent value="live" className="mt-4">
                <LivePanel bots={bots as any} onChanged={load} />
              </TabsContent>
            )}

            <TabsContent value="stats" className="mt-4">
              <StatsTable stats={stats} reversals={reverseCounts} />
            </TabsContent>

            <TabsContent value="backtest" className="mt-4">
              <div className="space-y-4" key={btResetKey} style={{ minHeight: '400px' }}>
                <Card className="border border-zinc-800 bg-zinc-900">
                  <CardHeader className="pb-2">
                    <CardTitle className="text-base text-zinc-300 flex items-center gap-2">
                      <BarChart2 className="w-4 h-4" />Backtest Configuration
                    </CardTitle>
                  </CardHeader>
                  <CardContent>
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">Symbol</label>
                        <input
                          type="text"
                          value={btSymbol}
                          onChange={e => setBtSymbol(e.target.value.toUpperCase())}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none focus:ring-1 focus:ring-zinc-500"
                          placeholder="BTCUSDT"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">Timeframe</label>
                        <select
                          value={btConfig.timeframe}
                          onChange={e => updateBtConfig("timeframe", e.target.value)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        >
                          {TIMEFRAMES.map(tf => (
                            <option key={tf} value={tf}>{tf}</option>
                          ))}
                        </select>
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">Start Date</label>
                        <input
                          type="date"
                          value={btStartDate}
                          onChange={e => setBtStartDate(e.target.value)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">End Date</label>
                        <input
                          type="date"
                          value={btEndDate}
                          onChange={e => setBtEndDate(e.target.value)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">Leverage</label>
                        <input
                          type="number"
                          value={btConfig.leverage}
                          onChange={e => updateBtConfig("leverage", parseInt(e.target.value) || 1)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                          min={1}
                          max={125}
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">Risk %</label>
                        <input
                          type="number"
                          step="0.1"
                          value={btConfig.risk_pct}
                          onChange={e => updateBtConfig("risk_pct", parseFloat(e.target.value) || 0)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">SL %</label>
                        <input
                          type="number"
                          step="0.05"
                          value={btConfig.sl_pct}
                          onChange={e => updateBtConfig("sl_pct", parseFloat(e.target.value) || 0)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">TP1 %</label>
                        <input
                          type="number"
                          step="0.05"
                          value={btConfig.tp1_pct}
                          onChange={e => updateBtConfig("tp1_pct", parseFloat(e.target.value) || 0)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">TP2 %</label>
                        <input
                          type="number"
                          step="0.1"
                          value={btConfig.tp2_pct}
                          onChange={e => updateBtConfig("tp2_pct", parseFloat(e.target.value) || 0)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">EMA Fast</label>
                        <input
                          type="number"
                          value={btConfig.ema_fast}
                          onChange={e => updateBtConfig("ema_fast", parseInt(e.target.value) || 1)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">EMA Slow</label>
                        <input
                          type="number"
                          value={btConfig.ema_slow}
                          onChange={e => updateBtConfig("ema_slow", parseInt(e.target.value) || 1)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">Volume Multiplier</label>
                        <input
                          type="number"
                          step="0.1"
                          value={btConfig.volume_multiplier}
                          onChange={e => updateBtConfig("volume_multiplier", parseFloat(e.target.value) || 1)}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none"
                        />
                      </div>
                      <div className="flex items-end">
                        <label className="flex items-center gap-2 cursor-pointer">
                          <input
                            type="checkbox"
                            checked={btConfig.htf_enabled}
                            onChange={e => updateBtConfig("htf_enabled", e.target.checked)}
                            className="rounded border-zinc-700 bg-zinc-800 text-green-500 focus:ring-green-500"
                          />
                          <span className="text-xs text-zinc-400">HTF Filter</span>
                        </label>
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">HTF EMA Fast</label>
                        <input
                          type="number"
                          value={btConfig.htf_ema_fast}
                          onChange={e => updateBtConfig("htf_ema_fast", parseInt(e.target.value) || 1)}
                          disabled={!btConfig.htf_enabled}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none disabled:opacity-50"
                        />
                      </div>
                      <div>
                        <label className="text-xs text-zinc-400 mb-1 block">HTF EMA Slow</label>
                        <input
                          type="number"
                          value={btConfig.htf_ema_slow}
                          onChange={e => updateBtConfig("htf_ema_slow", parseInt(e.target.value) || 1)}
                          disabled={!btConfig.htf_enabled}
                          className="w-full rounded-md border border-zinc-700 bg-zinc-800 px-3 py-1.5 text-sm text-zinc-300 focus:outline-none disabled:opacity-50"
                        />
                      </div>
                    </div>

                    <div className="mt-4 flex flex-wrap items-center gap-3">
                      <Button
                        onClick={handleRunBacktest}
                        disabled={btRunning}
                        className="flex items-center gap-2"
                      >
                        {btRunning ? (
                          <><RefreshCw className="w-4 h-4 animate-spin" />Running...</>
                        ) : (
                          <><Play className="w-4 h-4" />Run Backtest</>
                        )}
                      </Button>
                      <Button
                        onClick={handleApplyBacktestToBot}
                        variant="outline"
                        className="border-zinc-700 text-zinc-300 hover:bg-zinc-800 flex items-center gap-2"
                        title="Save current parameters to bot config"
                      >
                        <Settings className="w-4 h-4" />Load to Config
                      </Button>
                      {btError && (
                        <span className="text-red-400 text-sm">{btError}</span>
                      )}
                    </div>
                  </CardContent>
                </Card>

                {btResult && (
                  <>
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="flex items-center gap-2 text-zinc-400 text-xs mb-1">
                            <BarChart2 className="w-4 h-4" />Total Trades
                          </div>
                          <div className="text-2xl font-bold font-mono text-white">{btResult.total_trades}</div>
                        </CardContent>
                      </Card>
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="flex items-center gap-2 text-zinc-400 text-xs mb-1">
                            <TrendingUp className="w-4 h-4 text-green-400" />Win Rate
                          </div>
                          <div className="text-2xl font-bold font-mono text-green-400">{btResult.win_rate}%</div>
                          <div className="text-xs text-zinc-500 mt-1">{btResult.wins}W / {btResult.losses}L</div>
                        </CardContent>
                      </Card>
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="flex items-center gap-2 text-zinc-400 text-xs mb-1">
                            <DollarSign className="w-4 h-4" />Total PnL
                          </div>
                          <div className={`text-2xl font-bold font-mono ${btResult.total_pnl >= 0 ? "text-green-400" : "text-red-400"}`}>
                            {btResult.total_pnl >= 0 ? "+" : ""}{btResult.total_pnl.toFixed(4)}
                          </div>
                        </CardContent>
                      </Card>
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="flex items-center gap-2 text-zinc-400 text-xs mb-1">
                            <TrendingDown className="w-4 h-4 text-red-400" />Max Drawdown
                          </div>
                          <div className="text-2xl font-bold font-mono text-red-400">{btResult.max_drawdown}%</div>
                        </CardContent>
                      </Card>
                    </div>

                    <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="text-xs text-zinc-400 mb-1">Initial Balance</div>
                          <div className="text-lg font-bold font-mono text-white">${btResult.initial_balance.toFixed(2)}</div>
                        </CardContent>
                      </Card>
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="text-xs text-zinc-400 mb-1">Final Balance</div>
                          <div className={`text-lg font-bold font-mono ${btResult.final_balance >= btResult.initial_balance ? "text-green-400" : "text-red-400"}`}>
                            ${btResult.final_balance.toFixed(2)}
                          </div>
                        </CardContent>
                      </Card>
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="text-xs text-zinc-400 mb-1">Return</div>
                          <div className={`text-lg font-bold font-mono ${btResult.return_pct >= 0 ? "text-green-400" : "text-red-400"}`}>
                            {btResult.return_pct >= 0 ? "+" : ""}{btResult.return_pct}%
                          </div>
                        </CardContent>
                      </Card>
                      <Card className="border border-zinc-800 bg-zinc-900">
                        <CardContent className="pt-4 pb-3">
                          <div className="text-xs text-zinc-400 mb-1">Avg Win / Loss</div>
                          <div className="text-lg font-bold font-mono">
                            <span className="text-green-400">+{btResult.avg_win.toFixed(4)}</span>
                            {" / "}
                            <span className="text-red-400">{btResult.avg_loss.toFixed(4)}</span>
                          </div>
                        </CardContent>
                      </Card>
                    </div>

                    <div className="mt-4 flex justify-start">
                      <Button
                        onClick={handleApplyBacktestToBot}
                        variant="outline"
                        className="border-zinc-700 text-zinc-300 hover:bg-zinc-800 flex items-center gap-2"
                        title="Save these parameters to bot config"
                      >
                        <Settings className="w-4 h-4" />Load to Config
                      </Button>
                    </div>
                  </>
                )}
              </div>
            </TabsContent>

            <TabsContent value="optimizer" className="mt-4">
              <OptimizerTab
                jobId={optJobId}
                job={optJob}
                setJobId={setOptJobId}
                setJob={setOptJob}
                onApplyToBacktest={handleApplyToBacktest}
                symbol={optSymbol}
                setSymbol={setOptSymbol}
                start={optStart}
                setStart={setOptStart}
                end={optEnd}
                setEnd={setOptEnd}
                trials={optTrials}
                setTrials={setOptTrials}
                jobs={optJobs}
                setJobs={setOptJobs}
              />
            </TabsContent>

            <TabsContent value="recovery" className="mt-4">
              <RecoveryTab />
            </TabsContent>

            <TabsContent value="internal" className="mt-4">
              <div className="space-y-4">
                <Card className="border border-zinc-800 bg-zinc-900">
                  <CardHeader>
                    <CardTitle className="text-base text-zinc-300">Внутренний счёт (предоплата, комиссия 10%)</CardTitle>
                  </CardHeader>
                  <CardContent className="space-y-2 text-sm text-zinc-400">
                    <p>• Это <span className="text-zinc-200">предоплата за обслуживание</span>, а не кошелёк с торговой прибылью. Прибыль остаётся на биржевом счету и сюда <span className="text-zinc-200">не зачисляется</span>.</p>
                    <p>• При закрытии <span className="text-zinc-200">прибыльной</span> сделки с баланса списывается <span className="text-zinc-200">10% от её pnl</span> — с каждой, без high-water mark. Убыточная или нулевая сделка баланс не меняет.</p>
                    <p>• Пополнение — только вручную (сейчас владельцем, позже клиентом): форма ниже отправляет запрос от вашего имени, админ-токен добавляется сервером дашборда.</p>
                    <p>• <span className="text-zinc-200">Накопленный PnL</span> ниже — справочная статистика, на комиссию она не влияет. HWM больше не используется для расчёта.</p>
                    <p className="text-amber-300/90">• При балансе ≤ 0 списание уводит его в минус (долг); блокировка новых входов будет добавлена отдельно.</p>
                  </CardContent>
                </Card>

                <div className="rounded-md border border-zinc-800 bg-zinc-950 px-3 py-2 text-xs text-zinc-500">
                  Баланс клиента редактируется в карточке: откройте вкладку «Пользователи» и нажмите на строку клиента.
                </div>

                {internalError && (
                  <div className="rounded-md bg-red-900/30 border border-red-700/50 px-3 py-2 text-sm text-red-300">{internalError}</div>
                )}

                <div className="grid grid-cols-2 gap-4">
                  <Card className="border border-zinc-800 bg-zinc-900">
                    <CardHeader>
                      <CardTitle className="text-base text-zinc-300">Баланс</CardTitle>
                    </CardHeader>
                    <CardContent>
                      <div className="text-2xl font-bold text-zinc-100">{fmt(internalAccount?.balance_usd, 2)} USD</div>
                      {typeof internalAccount?.balance_usd === "number" && internalAccount.balance_usd <= 0 && (
                        <div className="text-xs text-amber-300 mt-1">
                          Баланс исчерпан — пополните, чтобы покрывать комиссию
                        </div>
                      )}
                      <div className="text-xs text-zinc-500 mt-1">
                        Накопленный PnL клиента: {fmt(internalAccount?.cum_pnl_usd, 2)} USD
                      </div>
                    </CardContent>
                  </Card>
                  <Card className="border border-zinc-800 bg-zinc-900">
                    <CardHeader>
                      <CardTitle className="text-base text-zinc-300">Операции</CardTitle>
                    </CardHeader>
                    <CardContent>
                      <div className="text-xs text-zinc-500">{internalTransactions.length} записей</div>
                    </CardContent>
                  </Card>
                </div>

                {internalLoading && (
                  <div className="flex items-center gap-2 text-sm text-zinc-500">
                    <RefreshCw className="w-4 h-4 animate-spin" /> Загрузка…
                  </div>
                )}

                <div className="rounded-md border border-zinc-800 bg-zinc-950 overflow-hidden">
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="border-b border-zinc-800 bg-zinc-900/50">
                          <th className="px-4 py-2 text-left text-xs text-zinc-500">Время</th>
                          <th className="px-4 py-2 text-left text-xs text-zinc-500">Тип</th>
                          <th className="px-4 py-2 text-right text-xs text-zinc-500">Сумма</th>
                          <th className="px-4 py-2 text-right text-xs text-zinc-500">Баланс после</th>
                          <th className="px-4 py-2 text-left text-xs text-zinc-500">Сделка</th>
                        </tr>
                      </thead>
                      <tbody>
                        {internalTransactions.map(tx => (
                          <tr key={tx.id} className="border-b border-zinc-800/50 hover:bg-zinc-900/30">
                            <td className="px-4 py-2 text-xs text-zinc-300">{fmtTime(tx.created_at)}</td>
                            <td className="px-4 py-2 text-xs">
                              <span className={`px-2 py-0.5 rounded-full text-xs ${
                                tx.type === "topup" || tx.type === "gift" ? "bg-emerald-500/15 text-emerald-300 border-emerald-500" :
                                tx.type === "fee" ? "bg-amber-500/15 text-amber-300 border-amber-500" :
                                "bg-zinc-800 text-zinc-400 border-zinc-700"
                              }`}>
                                {tx.type === "topup" ? "Пополнение" :
                                 tx.type === "gift" ? "Подарок" :
                                 tx.type === "fee" ? "Комиссия" :
                                 tx.type === "adjustment" ? "Корректировка" :
                                 tx.type === "refund" ? "Возврат" : tx.type}
                              </span>
                            </td>
                            <td className="px-4 py-2 text-xs text-right">
                              <span className={`font-mono ${tx.amount_usd >= 0 ? "text-emerald-300" : "text-red-300"}`}>
                                {tx.amount_usd >= 0 ? "+" : ""}{fmt(tx.amount_usd, 4)}
                              </span>
                            </td>
                            <td className="px-4 py-2 text-xs text-right text-zinc-300">{fmt(tx.balance_after_usd, 4)}</td>
                            <td className="px-4 py-2 text-xs text-zinc-500">{tx.related_trade_id ?? "—"}</td>
                          </tr>
                        ))}
                        {internalTransactions.length === 0 && (
                          <tr>
                            <td colSpan={5} className="px-4 py-4 text-center text-xs text-zinc-500">Нет транзакций</td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            </TabsContent>

            <TabsContent value="users" className="mt-4">
              <div className="space-y-4">
                <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                  <div>
                    <h3 className="text-base font-semibold text-zinc-200">Пользователи платформы</h3>
                    <p className="text-xs text-zinc-500">
                      Регистрация — через Telegram на странице{" "}
                      <a
                        href="https://osdal.duckdns.org/scalper-register/"
                        target="_blank"
                        rel="noreferrer"
                        className="text-sky-400 hover:underline"
                      >
                        osdal.duckdns.org/scalper-register
                      </a>
                    </p>
                  </div>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={loadUsers}
                    disabled={regLoading}
                    className="text-xs"
                  >
                    <RefreshCw className={`w-3.5 h-3.5 mr-1.5 ${regLoading ? "animate-spin" : ""}`} />
                    Обновить
                  </Button>
                </div>

                <Card className="border border-zinc-800 bg-zinc-900">
                  <CardHeader>
                    <CardTitle className="text-base text-zinc-300">Подарок при регистрации</CardTitle>
                  </CardHeader>
                  <CardContent className="space-y-2">
                    <p className="text-xs text-zinc-500">
                      Начисляется на внутренний счёт каждого нового клиента при регистрации через Telegram. При значении 0 подарок не начисляется.
                    </p>
                    <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                      <input
                        type="number"
                        min="0"
                        step="0.01"
                        placeholder="0.00"
                        value={giftAmount}
                        onChange={e => setGiftAmount(e.target.value)}
                        onKeyDown={e => { if (e.key === "Enter") void handleSaveGift(); }}
                        className="rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-sky-500 focus:outline-none sm:w-48"
                      />
                      <span className="text-sm text-zinc-400">USD</span>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => void handleSaveGift()}
                        disabled={giftBusy}
                        className="text-xs"
                      >
                        {giftBusy ? <RefreshCw className="w-3.5 h-3.5 mr-1.5 animate-spin" /> : null}
                        Сохранить
                      </Button>
                    </div>
                  </CardContent>
                </Card>

                <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                  <Card className="border border-zinc-800 bg-zinc-900">
                    <CardContent className="p-3">
                      <div className="flex items-center gap-2 text-xs text-zinc-500">
                        <Users className="w-3.5 h-3.5" /> Всего
                      </div>
                      <div className="mt-1 text-xl font-bold text-zinc-100">{regStats?.total ?? "—"}</div>
                    </CardContent>
                  </Card>
                  <Card className="border border-zinc-800 bg-zinc-900">
                    <CardContent className="p-3">
                      <div className="flex items-center gap-2 text-xs text-zinc-500">
                        <CheckCircle2 className="w-3.5 h-3.5" /> Активных
                      </div>
                      <div className="mt-1 text-xl font-bold text-emerald-300">{regStats?.active ?? "—"}</div>
                    </CardContent>
                  </Card>
                  <Card className="border border-zinc-800 bg-zinc-900">
                    <CardContent className="p-3">
                      <div className="flex items-center gap-2 text-xs text-zinc-500">
                        <User className="w-3.5 h-3.5" /> Через Telegram
                      </div>
                      <div className="mt-1 text-xl font-bold text-sky-300">{regStats?.telegram ?? "—"}</div>
                    </CardContent>
                  </Card>
                  <Card className="border border-zinc-800 bg-zinc-900">
                    <CardContent className="p-3">
                      <div className="flex items-center gap-2 text-xs text-zinc-500">
                        <Ban className="w-3.5 h-3.5" /> Заблокировано
                      </div>
                      <div className="mt-1 text-xl font-bold text-red-300">{regStats?.blocked ?? "—"}</div>
                    </CardContent>
                  </Card>
                </div>

                {regError && (
                  <div className="rounded-md bg-red-900/30 border border-red-700/50 px-3 py-2 text-sm text-red-300">
                    {regError}
                    <div className="mt-1 text-xs text-red-400/80">
                      Проверьте, что сервис регистрации запущен: <code>systemctl status tradingbot-registration</code>
                    </div>
                  </div>
                )}

                <div className="rounded-md border border-zinc-800 bg-blue-950/20 px-3 py-2 text-xs text-sky-300/90">
                  Нажмите на строку клиента, чтобы открыть его карточку и изменить баланс.
                </div>

                <div className="rounded-md border border-zinc-800 bg-zinc-950 overflow-hidden">
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="border-b border-zinc-800 bg-zinc-900/50">
                          <th className="px-3 py-2 text-left text-xs text-zinc-500">Пользователь</th>
                          <th className="px-3 py-2 text-left text-xs text-zinc-500">Telegram ID</th>
                          <th className="px-3 py-2 text-center text-xs text-zinc-500">Статус</th>
                          <th className="px-3 py-2 text-right text-xs text-zinc-500">Баланс</th>
                          <th className="px-3 py-2 text-center text-xs text-zinc-500">Согласие</th>
                          <th className="px-3 py-2 text-center text-xs text-zinc-500">Ботов</th>
                          <th className="px-3 py-2 text-left text-xs text-zinc-500">Регистрация</th>
                          <th className="px-3 py-2 text-right text-xs text-zinc-500">Действие</th>
                        </tr>
                      </thead>
                      <tbody>
                        {regUsers.map(u => {
                          const name = [u.first_name, u.last_name].filter(Boolean).join(" ") || u.email;
                          return (
                            <tr
                              key={u.id}
                              className={`border-b border-zinc-800/50 hover:bg-zinc-900/30 ${u.client_id ? "cursor-pointer" : ""}`}
                              onClick={(e) => {
                                // Клики по кнопкам/ссылкам внутри строки не открывают карточку
                                if ((e.target as HTMLElement).closest("button, a")) return;
                                void openClient(u);
                              }}
                              title={u.client_id ? "Открыть карточку клиента" : undefined}
                            >
                              <td className="px-3 py-2">
                                <div className="flex items-center gap-2">
                                  {u.photo_url ? (
                                    <img src={u.photo_url} alt="" className="w-7 h-7 rounded-full object-cover border border-zinc-700" />
                                  ) : (
                                    <div className="w-7 h-7 rounded-full bg-zinc-800 border border-zinc-700 flex items-center justify-center text-[10px] text-zinc-400">
                                      {name.slice(0, 2).toUpperCase()}
                                    </div>
                                  )}
                                  <div className="min-w-0">
                                    <div className="truncate text-xs text-zinc-200 max-w-[160px]">{name}</div>
                                    <div className="truncate text-[11px] text-zinc-500 max-w-[160px]">
                                      {u.telegram_username ? `@${u.telegram_username}` : u.email}
                                    </div>
                                  </div>
                                  {u.profile_url && (
                                    <a
                                      href={"https://osdal.duckdns.org" + u.profile_url}
                                      target="_blank"
                                      rel="noreferrer"
                                      title="Открыть публичный профиль"
                                      onClick={(e) => e.stopPropagation()}
                                      className="shrink-0 text-zinc-500 hover:text-sky-300"
                                    >
                                      <Link2 className="w-3.5 h-3.5" />
                                    </a>
                                  )}
                                </div>
                              </td>
                              <td className="px-3 py-2 text-xs text-zinc-400 font-mono">
                                {u.telegram_id ?? "—"}
                              </td>
                              <td className="px-3 py-2 text-center">
                                <span className={`px-2 py-0.5 rounded-full text-[11px] border ${
                                  u.status === "active"
                                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-600/50"
                                    : u.status === "blocked"
                                      ? "bg-red-500/15 text-red-300 border-red-600/50"
                                      : "bg-amber-500/15 text-amber-300 border-amber-600/50"
                                }`}>
                                  {u.status === "active" ? "активен" : u.status === "blocked" ? "заблокирован" : u.status}
                                </span>
                              </td>
                              <td className="px-3 py-2 text-right text-xs font-mono text-zinc-300">
                                {fmt(u.balance_usd, 2)}
                              </td>
                              <td className="px-3 py-2 text-center">
                                {u.consent_messages ? (
                                  <span className="text-emerald-300 text-xs" title={u.consent_at || ""}>✓</span>
                                ) : (
                                  <span className="text-red-400 text-xs">—</span>
                                )}
                              </td>
                              <td className="px-3 py-2 text-center text-xs text-zinc-400">{u.bots_count}</td>
                              <td className="px-3 py-2 text-xs text-zinc-400 whitespace-nowrap">{fmtTime(u.created_at)}</td>
                              <td className="px-3 py-2 text-right">
                                <div className="flex items-center justify-end gap-1.5">
                                  <Button
                                    variant="outline"
                                    size="sm"
                                    disabled={regBusy === u.id || u.role === "owner"}
                                    onClick={(e) => { e.stopPropagation(); handleRegToggleStatus(u); }}
                                    className="text-[11px] h-7"
                                  >
                                    {u.status === "blocked" ? "Разблокировать" : "Заблокировать"}
                                  </Button>
                                  <Button
                                    variant="outline"
                                    size="sm"
                                    title="Удалить пользователя"
                                    disabled={regBusy === u.id || u.role === "owner"}
                                    onClick={(e) => { e.stopPropagation(); handleRegDelete(u); }}
                                    className="text-[11px] h-7 border-red-800/60 text-red-300 hover:bg-red-900/30 hover:text-red-200"
                                  >
                                    <Trash2 className="w-3.5 h-3.5" />
                                  </Button>
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                        {regUsers.length === 0 && (
                          <tr>
                            <td colSpan={8} className="px-4 py-6 text-center text-xs text-zinc-500">
                              {regLoading ? "Загрузка…" : "Пока никто не зарегистрировался"}
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            </TabsContent>
            <TabsContent value="recommendations" className="mt-4">
              <RecommendationsTab
                indicators={Object.values(indicators)}
                bots={bots}
                loading={indicatorsLoading}
                onChanged={() => refreshBots()}
                onOpenManual={setManualSymbol}
              />
            </TabsContent>
            <TabsContent value="trend" className="mt-4">
              <TrendTab bots={bots} />
            </TabsContent>
            <TabsContent value="ops" className="mt-4">
              <OpsControl />
            </TabsContent>
          </Tabs>
        </div>
      )}

      {/* Карточка клиента: открывается по клику на строку в списке пользователей */}
      {clientDetail && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
          onClick={() => setClientDetail(null)}
        >
          <div
            className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-xl border border-zinc-700 bg-zinc-900 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-4">
              <div>
                <h3 className="text-base font-semibold text-zinc-100">Клиент #{clientDetail.client.id}</h3>
                <p className="text-xs text-zinc-500">
                  {clientDetailUser
                    ? ([clientDetailUser.first_name, clientDetailUser.last_name].filter(Boolean).join(" ") || clientDetailUser.email)
                    : clientDetail.client.email}
                  {" · "}{clientDetail.client.email}
                </p>
              </div>
              <Button variant="outline" size="sm" onClick={() => setClientDetail(null)}>Закрыть</Button>
            </div>

            <div className="space-y-4 p-5">
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                <Card className="border border-zinc-800 bg-zinc-950">
                  <CardContent className="p-3">
                    <div className="text-xs text-zinc-500">Баланс</div>
                    <div className="mt-1 text-xl font-bold text-zinc-100">{fmt(clientDetail.account.balance_usd, 2)} USD</div>
                  </CardContent>
                </Card>
                <Card className="border border-zinc-800 bg-zinc-950">
                  <CardContent className="p-3">
                    <div className="text-xs text-zinc-500">Накопленный PnL</div>
                    <div className="mt-1 text-xl font-bold text-zinc-100">{fmt(clientDetail.account.cum_pnl_usd, 2)} USD</div>
                  </CardContent>
                </Card>
                <Card className="border border-zinc-800 bg-zinc-950">
                  <CardContent className="p-3">
                    <div className="text-xs text-zinc-500">Статус</div>
                    <div className="mt-1 text-sm text-zinc-200">{clientDetail.client.status}</div>
                  </CardContent>
                </Card>
              </div>

              <Card className="border border-zinc-800 bg-zinc-950">
                <CardHeader>
                  <CardTitle className="text-sm text-zinc-300">Изменить баланс</CardTitle>
                </CardHeader>
                <CardContent className="space-y-2">
                  <p className="text-xs text-zinc-500">
                    Введите новое значение баланса — разница будет записана в журнал как корректировка. Можно и пополнить, и списать.
                  </p>
                  <div className="flex flex-col gap-2 sm:flex-row">
                    <input
                      type="number"
                      step="0.01"
                      placeholder="Новый баланс, USD"
                      value={clientBalanceInput}
                      onChange={e => setClientBalanceInput(e.target.value)}
                      onKeyDown={e => { if (e.key === "Enter") void handleSaveClientBalance(); }}
                      className="rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 focus:border-sky-500 focus:outline-none sm:w-56"
                    />
                    <input
                      type="text"
                      placeholder="Причина (необязательно)"
                      value={clientBalanceReason}
                      onChange={e => setClientBalanceReason(e.target.value)}
                      onKeyDown={e => { if (e.key === "Enter") void handleSaveClientBalance(); }}
                      className="flex-1 rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-sky-500 focus:outline-none"
                    />
                    <Button size="sm" onClick={() => void handleSaveClientBalance()} disabled={clientBusy}>
                      {clientBusy ? <RefreshCw className="w-4 h-4 mr-1.5 animate-spin" /> : <DollarSign className="w-4 h-4 mr-1.5" />}
                      Сохранить
                    </Button>
                  </div>
                </CardContent>
              </Card>

              <Card className="border border-zinc-800 bg-zinc-950">
                <CardHeader>
                  <CardTitle className="text-sm text-zinc-300">Ключи Binance</CardTitle>
                </CardHeader>
                <CardContent className="space-y-2">
                  {!clientDetail.masterKeyReady && (
                    <div className="rounded-md bg-amber-900/30 border border-amber-700/50 px-3 py-2 text-xs text-amber-300">
                      PLATFORM_MASTER_KEY не задан — сохранённые ключи не будут использоваться.
                    </div>
                  )}
                  {clientDetail.key ? (
                    <div className="flex items-center justify-between rounded-md border border-zinc-800 bg-zinc-900 px-3 py-2 text-xs">
                      <div>
                        <div className="font-mono text-zinc-200">{clientDetail.key.mask}</div>
                        <div className="text-zinc-500">
                          {clientDetail.key.label || "Без названия"} · {clientDetail.key.status}
                          {" · "}{clientDetail.key.ipWhitelisted ? "IP-привязка" : "без IP-привязки"}
                        </div>
                      </div>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => void handleDeleteKeys()}
                        disabled={clientBusy}
                        className="border-red-800/60 text-red-300 hover:bg-red-900/30"
                      >
                        Удалить
                      </Button>
                    </div>
                  ) : (
                    <div className="text-xs text-zinc-500">Ключ не сохранён — бот использует общий ключ из окружения.</div>
                  )}
                  <div className="flex flex-col gap-2 sm:flex-row">
                    <input
                      type="text"
                      autoComplete="off"
                      placeholder="API key"
                      value={apiKeyInput}
                      onChange={e => setApiKeyInput(e.target.value)}
                      className="flex-1 rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-sky-500 focus:outline-none"
                    />
                    <input
                      type="password"
                      autoComplete="new-password"
                      placeholder="API secret"
                      value={apiSecretInput}
                      onChange={e => setApiSecretInput(e.target.value)}
                      onKeyDown={e => { if (e.key === "Enter") void handleSaveKeys(); }}
                      className="flex-1 rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-sky-500 focus:outline-none"
                    />
                    <input
                      type="text"
                      placeholder="Название (необязательно)"
                      value={keyLabel}
                      onChange={e => setKeyLabel(e.target.value)}
                      className="rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-600 focus:border-sky-500 focus:outline-none sm:w-40"
                    />
                    <Button size="sm" onClick={() => void handleSaveKeys()} disabled={clientBusy}>
                      {clientBusy ? <RefreshCw className="w-4 h-4 mr-1.5 animate-spin" /> : <KeyRound className="w-4 h-4 mr-1.5" />}
                      Сохранить
                    </Button>
                  </div>
                  <p className="text-xs text-zinc-500">
                    Секрет шифруется AES-256-GCM и никогда не отображается в дашборде. Для ключа включите права Futures и привязку к IP сервера; вывод средств не нужен.
                  </p>
                </CardContent>
              </Card>

              <div className="rounded-md border border-zinc-800 bg-zinc-950 overflow-hidden">
                <div className="border-b border-zinc-800 px-3 py-2 text-xs text-zinc-400">
                  История позиций ({clientPositions.length}) — нажмите, чтобы раскрыть ноги
                </div>
                <div className="max-h-72 overflow-y-auto">
                  <table className="w-full text-sm">
                    <thead className="sticky top-0 bg-zinc-900">
                      <tr>
                        <th className="px-3 py-2 text-left text-xs text-zinc-500">Пара</th>
                        <th className="px-3 py-2 text-left text-xs text-zinc-500">Направление</th>
                        <th className="px-3 py-2 text-left text-xs text-zinc-500">Тип</th>
                        <th className="px-3 py-2 text-right text-xs text-zinc-500">Вход</th>
                        <th className="px-3 py-2 text-right text-xs text-zinc-500">PnL</th>
                        <th className="px-3 py-2 text-center text-xs text-zinc-500">Ног</th>
                        <th className="px-3 py-2 text-left text-xs text-zinc-500">Время</th>
                      </tr>
                    </thead>
                    <tbody>
                      {clientPositions.map(p => (
                        <Fragment key={p.id}>
                          <tr
                            className="border-b border-zinc-800/50 hover:bg-zinc-900/40 cursor-pointer"
                            onClick={() => setExpandedPosition(expandedPosition === p.id ? null : p.id)}
                          >
                            <td className="px-3 py-2 text-xs text-zinc-200">{p.symbol}</td>
                            <td className={`px-3 py-2 text-xs ${p.direction === "LONG" ? "text-emerald-300" : "text-red-300"}`}>
                              {p.direction}{p.is_open ? " • открыта" : ""}
                            </td>
                            <td className="px-3 py-2 text-xs">
                              {p.is_manual || String(p.preset ?? "").trim().toLowerCase() === "manual" ? (
                                <Badge variant="outline" className="whitespace-nowrap border-amber-500/50 bg-amber-500/15 text-[10px] text-amber-300" title="Позиция открыта ручным ордером">
                                  Ручной ордер
                                </Badge>
                              ) : (
                                <span className="text-zinc-500">{p.preset || "—"}</span>
                              )}
                            </td>
                            <td className="px-3 py-2 text-xs text-right font-mono text-zinc-300">{fmt(p.entry_price, 6)}</td>
                            <td className={`px-3 py-2 text-xs text-right font-mono ${(p.cycle_pnl ?? p.pnl ?? 0) >= 0 ? "text-emerald-300" : "text-red-300"}`}>
                              {fmt(p.cycle_pnl ?? p.pnl, 4)}
                            </td>
                            <td className="px-3 py-2 text-center text-xs text-zinc-400">{p.legs.length}</td>
                            <td className="px-3 py-2 text-xs text-zinc-500">{fmtTime(p.entry_time)}</td>
                          </tr>
                          {expandedPosition === p.id && (
                            <tr className="border-b border-zinc-800/50 bg-zinc-900/60">
                              <td colSpan={7} className="px-3 py-2">
                                <div className="space-y-1">
                                  {p.legs.map(leg => (
                                    <div key={leg.id} className="flex items-center justify-between gap-2 rounded bg-zinc-950 px-2 py-1.5 text-xs">
                                      <span className="text-zinc-400">Нога {leg.leg_index + 1}</span>
                                      <span className={leg.direction === "LONG" ? "text-emerald-300" : "text-red-300"}>{leg.direction}</span>
                                      <span className="font-mono text-zinc-300">вх {fmt(leg.entry_price, 6)}</span>
                                      <span className="font-mono text-zinc-300">вых {leg.exit_price == null ? "—" : fmt(leg.exit_price, 6)}</span>
                                      <span className="font-mono text-zinc-300">qty {fmt(leg.qty, 4)}</span>
                                      <span className={`font-mono ${leg.is_open ? "text-sky-300" : (leg.pnl ?? 0) >= 0 ? "text-emerald-300" : "text-red-300"}`}>
                                        {leg.is_open ? "открыта" : fmt(leg.pnl, 4)}
                                      </span>
                                      <span className="text-zinc-500">{leg.exit_reason || "—"}</span>
                                    </div>
                                  ))}
                                </div>
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      ))}
                      {clientPositions.length === 0 && (
                        <tr><td colSpan={7} className="px-3 py-4 text-center text-xs text-zinc-500">Позиций нет</td></tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>

              <div className="rounded-md border border-zinc-800 bg-zinc-950 overflow-hidden">
                <div className="border-b border-zinc-800 px-3 py-2 text-xs text-zinc-400">
                  Операции ({clientDetail.transactions.length})
                </div>
                <div className="max-h-64 overflow-y-auto">
                  <table className="w-full text-sm">
                    <thead className="sticky top-0 bg-zinc-900">
                      <tr>
                        <th className="px-3 py-2 text-left text-xs text-zinc-500">Время</th>
                        <th className="px-3 py-2 text-left text-xs text-zinc-500">Тип</th>
                        <th className="px-3 py-2 text-right text-xs text-zinc-500">Сумма</th>
                        <th className="px-3 py-2 text-right text-xs text-zinc-500">Баланс после</th>
                      </tr>
                    </thead>
                    <tbody>
                      {clientDetail.transactions.map(tx => (
                        <tr key={tx.id} className="border-b border-zinc-800/50">
                          <td className="px-3 py-2 text-xs text-zinc-400">{fmtTime(tx.created_at)}</td>
                          <td className="px-3 py-2 text-xs text-zinc-300">{tx.type}</td>
                          <td className={`px-3 py-2 text-xs text-right font-mono ${tx.amount_usd >= 0 ? "text-emerald-300" : "text-red-300"}`}>
                            {tx.amount_usd >= 0 ? "+" : ""}{fmt(tx.amount_usd, 4)}
                          </td>
                          <td className="px-3 py-2 text-xs text-right text-zinc-300">{fmt(tx.balance_after_usd, 4)}</td>
                        </tr>
                      ))}
                      {clientDetail.transactions.length === 0 && (
                        <tr><td colSpan={4} className="px-3 py-4 text-center text-xs text-zinc-500">Нет операций</td></tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {manualSymbol && (
        <ManualTradeDialog
          key={manualDialogPrefill != null ? `order-${manualDialogPrefill.id}` : manualSymbol}
          symbol={manualSymbol}
          modeEnabled={fleetMode?.mode === "manual"}
          onClose={() => { setManualSymbol(null); setManualDialogPrefill(null); }}
          onOpened={() => { void load(); }}
          initialOrder={manualDialogPrefill}
        />
      )}
    </div>
  );
}

