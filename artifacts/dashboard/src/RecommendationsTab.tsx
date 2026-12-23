import { useMemo, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "./components/ui/card";
import { Badge } from "./components/ui/badge";
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from "./components/ui/table";
import { RefreshCw, Sparkles } from "lucide-react";
import { startBot, stopBot, type MarketIndicator } from "./hooks/useApi";
import { Button } from "./components/ui/button";
export interface RecommendationBot {
  symbol: string;
  mode: string;
  is_running: boolean;
  stop_requested?: boolean | null;
  timeframe?: string;
  position: { direction: string; entry_price?: number; remaining_qty?: number } | null;
}

interface Props {
  indicators: MarketIndicator[];
  bots: RecommendationBot[];
  loading?: boolean;
  onChanged?: () => void;
  onOpenManual?: (symbol: string) => void;
}

type SortKey = "score" | "atr" | "ema" | "move" | "symbol";
type FilterKey = "all" | "running" | "stopped" | "open" | "flat";

function fmtPct(n: number | null | undefined, d = 2) {
  if (n == null || !Number.isFinite(n)) return "—";
  return `${n >= 0 ? "+" : ""}${n.toFixed(d)}%`;
}

function fmtPrice(n: number | null | undefined) {
  if (n == null || !Number.isFinite(n)) return "—";
  if (n === 0) return "0";
  const abs = Math.abs(n);
  if (abs >= 1000) return n.toFixed(2);
  if (abs >= 1) return n.toFixed(4);
  if (abs >= 0.01) return n.toFixed(5);
  return n.toPrecision(6);
}

/**
 * Рекомендательный балл 0..100 — «идёт ли движение на 4h прямо сейчас».
 * Считается на сервере в marketIndicators.ts (единый источник с авто-режимом):
 *
 *   ход 12ч = изменение close за 3 последних закрытых 4h-бара;
 *   сила    = min(|ход 12ч| / (1.0 × ATR%), 1);
 *   чистота = |net| / Σ|Δclose| за те же бары (Kaufman ER, 0..1);
 *   балл    = 100 × сила × чистота.
 *
 * Произведение, а не сумма: большой, но рваный ход (пила) балла не получает.
 * Наклон EMA20 за 40 ч больше не участвует — он держал 95+ ещё 1–2 дня после
 * окончания движения. Состояние бота (запущен/позиция/ждёт флэт) не входит.
 */
export function recommendationScore(ind: MarketIndicator): number | null {
  return ind.recommendation_score ?? null;
}

function verdict(score: number): { label: string; cls: string } {
  if (score >= 70) return { label: "сильное", cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/40" };
  if (score >= 50) return { label: "умеренное", cls: "bg-yellow-500/15 text-yellow-300 border-yellow-500/40" };
  return { label: "слабое", cls: "bg-red-500/15 text-red-300 border-red-500/40" };
}

function atrCls(regime: MarketIndicator["atr_regime"]) {
  if (regime === "LOW") return "bg-sky-500/15 text-sky-300 border-sky-500/40";
  if (regime === "MID") return "bg-emerald-500/15 text-emerald-300 border-emerald-500/40";
  if (regime === "HIGH") return "bg-amber-500/15 text-amber-300 border-amber-500/40";
  return "bg-zinc-800 text-zinc-400 border-zinc-700";
}


export default function RecommendationsTab({ indicators, bots, loading, onChanged, onOpenManual }: Props) {
  const [sortKey, setSortKey] = useState<SortKey>("score");
  const [filter, setFilter] = useState<FilterKey>("all");
  const [busyBot, setBusyBot] = useState<string | null>(null);

  async function handleBotAction(symbol: string, action: "start" | "stop") {
    setBusyBot(symbol);
    try {
      if (action === "start") {
        await startBot(symbol);
      } else {
        await stopBot(symbol);
      }
      // Не вызываем refreshBots() здесь — он может иметь побочные эффекты на
      // все боты. Список обновится сам через обычный интервал опроса (15с).
    } catch (e) {
      console.error(`[Recommendations] ${action} ${symbol} failed:`, e);
    } finally {
      setBusyBot(null);
    }
  }

  const botBySymbol = useMemo(() => {
    const m = new Map<string, RecommendationBot>();
    for (const b of bots) m.set(b.symbol, b);
    return m;
  }, [bots]);

  const rows = useMemo(() => {
    return indicators
      .map((ind) => {
        const bot = botBySymbol.get(ind.symbol);
        return { ind, bot, score: recommendationScore(ind) };
      })
      .filter(({ bot }) => {
        if (filter === "running") return !!bot?.is_running;
        if (filter === "stopped") return !bot?.is_running;
        if (filter === "open") return !!bot?.position;
        if (filter === "flat") return !bot?.position;
        return true;
      })
      .sort((a, b) => {
        if (sortKey === "score") {
          // При равном балле (оба 100) первыми идут те, у кого больше ход
          // за 12 ч в ATR и чище движение.
          return (b.score ?? -1) - (a.score ?? -1)
            || (b.ind.move_atr ?? 0) - (a.ind.move_atr ?? 0)
            || (b.ind.move_efficiency ?? 0) - (a.ind.move_efficiency ?? 0)
            || a.ind.symbol.localeCompare(b.ind.symbol);
        }
        if (sortKey === "atr") return (b.ind.atr_pct ?? -1) - (a.ind.atr_pct ?? -1) || a.ind.symbol.localeCompare(b.ind.symbol);
        if (sortKey === "ema") return Math.abs(b.ind.ema_dev_pct ?? 0) - Math.abs(a.ind.ema_dev_pct ?? 0) || a.ind.symbol.localeCompare(b.ind.symbol);
        if (sortKey === "move") return (b.ind.move_atr ?? -1) - (a.ind.move_atr ?? -1) || a.ind.symbol.localeCompare(b.ind.symbol);
        return a.ind.symbol.localeCompare(b.ind.symbol);
      });
  }, [indicators, botBySymbol, sortKey, filter]);

  const strong = rows.filter((r) => (r.score ?? -1) >= 70).length;
  const moderate = rows.filter((r) => (r.score ?? -1) >= 50 && (r.score ?? -1) < 70).length;
  const weak = rows.filter((r) => (r.score ?? -1) < 50).length;
  const updatedAt = indicators.reduce<string | null>((acc, i) => {
    if (!i.updated_at) return acc;
    return !acc || i.updated_at > acc ? i.updated_at : acc;
  }, null);

  return (
    <Card className="border border-zinc-800 bg-zinc-900 text-white">
      <CardHeader className="pb-2">
        <CardTitle className="flex flex-wrap items-center gap-2 text-base text-zinc-200">
          <Sparkles className="h-4 w-4 text-amber-300" />
          Рекомендации по символам
          <span className="text-xs font-normal text-zinc-500">
            справочно · торговая логика ботов не изменяется
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-emerald-300">
            сильное: {strong}
          </span>
          <span className="rounded-full border border-yellow-500/40 bg-yellow-500/15 px-2 py-0.5 text-yellow-300">
            умеренное: {moderate}
          </span>
          <span className="rounded-full border border-red-500/40 bg-red-500/15 px-2 py-0.5 text-red-300">
            слабое: {weak}
          </span>
          <span className="text-zinc-500">всего: {rows.length}</span>
          {updatedAt && (
            <span className="text-zinc-600">
              обновлено: {new Date(updatedAt).toLocaleTimeString("ru-RU")}
            </span>
          )}
        </div>

        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <label className="flex items-center gap-1 text-zinc-400">
              Сортировка:
              <select
                value={sortKey}
                onChange={(e) => setSortKey(e.target.value as SortKey)}
                className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-zinc-200 focus:outline-none focus:ring-1 focus:ring-zinc-500"
              >
                <option value="score">по баллу (убывание)</option>
                <option value="atr">по ATR% (убывание)</option>
                <option value="ema">по отклонению от EMA20 (убывание)</option>
                <option value="move">по ходу за 12ч (×ATR, убывание)</option>
                <option value="symbol">по символу (А–Я)</option>
              </select>
            </label>
            <label className="flex items-center gap-1 text-zinc-400">
              Фильтр:
              <select
                value={filter}
                onChange={(e) => setFilter(e.target.value as FilterKey)}
                className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-zinc-200 focus:outline-none focus:ring-1 focus:ring-zinc-500"
              >
                <option value="all">все</option>
                <option value="running">запущенные боты</option>
                <option value="stopped">остановленные боты</option>
                <option value="flat">без открытой позиции</option>
                <option value="open">с открытой позицией</option>
              </select>
            </label>
          </div>
          <div className="text-xs text-zinc-500">
            ATR14%, ход 12ч и чистота — по закрытым 4h klines, кэш ~2 мин
          </div>
        </div>

        {loading && rows.length === 0 ? (
          <div className="py-10 text-center text-sm text-zinc-500">Загрузка индикаторов…</div>
        ) : rows.length === 0 ? (
          <div className="py-10 text-center text-sm text-zinc-500">Нет данных для отображения.</div>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-zinc-800">
            <Table>
              <TableHeader>
                <TableRow className="border-zinc-800 hover:bg-transparent">
                  <TableHead className="w-8 text-zinc-500">#</TableHead>
                  <TableHead className="text-zinc-400">Символ</TableHead>
                  <TableHead className="text-zinc-400">Балл</TableHead>
                  <TableHead className="text-right text-zinc-400">Цена</TableHead>
                  <TableHead className="text-right text-zinc-400">ATR 14</TableHead>
                  <TableHead className="text-right text-zinc-400">EMA20</TableHead>
                  <TableHead className="text-right text-zinc-400">Цена / EMA20</TableHead>
                  <TableHead className="text-right text-zinc-400">Ход 12ч</TableHead>
                  <TableHead className="text-zinc-400">Бот</TableHead>
                  <TableHead className="text-zinc-400">Позиция</TableHead>
                  <TableHead className="text-zinc-400">Управление</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map(({ ind, bot, score }, idx) => {
                  const v = score != null ? verdict(score) : null;
                  return (
                    <TableRow key={`${ind.symbol}-${ind.timeframe}`} className="border-zinc-800">
                      <TableCell className="text-xs text-zinc-600">{idx + 1}</TableCell>
                      <TableCell>
                        <div className="flex flex-wrap items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => onOpenManual?.(ind.symbol)}
                            className="rounded px-1 py-0.5 -mx-1 font-semibold text-zinc-100 transition hover:bg-zinc-800 hover:text-sky-300"
                            title={onOpenManual ? "Открыть график и ручной одноразовый вход" : undefined}
                          >
                            {ind.symbol}
                          </button>
                          <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-400">
                            {ind.timeframe}
                          </span>
                          {bot && (
                            <span className={`rounded px-1.5 py-0.5 text-[10px] ${bot.mode === "live" ? "bg-red-500/15 text-red-300" : "bg-zinc-800 text-zinc-400"}`}>
                              {bot.mode.toUpperCase()}
                            </span>
                          )}
                        </div>
                        {ind.error && (
                          <div className="mt-0.5 max-w-[220px] truncate text-[10px] text-red-400" title={ind.error}>
                            {ind.error}
                          </div>
                        )}
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono font-semibold">{score ?? "—"}</span>
                          {v && (
                            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${v.cls}`}>{v.label}</span>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-zinc-300">
                        ${fmtPrice(ind.price)}
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex items-center justify-end gap-1.5">
                          <span className="font-mono text-zinc-200">
                            {ind.atr_pct != null ? `${ind.atr_pct.toFixed(2)}%` : "—"}
                          </span>
                          <span className={`rounded border px-1.5 py-0.5 text-[10px] ${atrCls(ind.atr_regime)}`}>
                            {ind.atr_regime ?? "—"}
                          </span>
                        </div>
                        {ind.atr_percentile != null && (
                          <div className="text-[10px] text-zinc-500">
                            перцентиль {(ind.atr_percentile * 100).toFixed(0)}%
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="text-right font-mono text-zinc-300">
                        ${fmtPrice(ind.ema20)}
                      </TableCell>
                      <TableCell className="text-right">
                        <span className={`font-mono ${ind.ema_dev_pct == null ? "text-zinc-500" : ind.ema_dev_pct >= 0 ? "text-emerald-400" : "text-red-400"}`}>
                          {fmtPct(ind.ema_dev_pct)}
                        </span>
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex flex-col items-end">
                          <span
                            className={`font-mono ${
                              ind.move_pct == null
                                ? "text-zinc-500"
                                : ind.move_pct >= 0
                                  ? "text-emerald-400"
                                  : "text-red-400"
                            }`}
                          >
                            {fmtPct(ind.move_pct)}
                          </span>
                          <span className="text-[10px] text-zinc-500">
                            {ind.move_atr != null ? `${ind.move_atr.toFixed(2)}× ATR` : "—"}
                            {ind.move_efficiency != null
                              ? ` · чистота ${Math.round(ind.move_efficiency * 100)}%`
                              : ""}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell>
                        {bot ? (
                          <div className="flex flex-col gap-0.5">
                            <span className={bot.is_running ? "text-emerald-300" : "text-zinc-500"}>
                              {bot.is_running ? "● RUNNING" : "○ STOPPED"}
                            </span>
                            {bot.is_running && bot.stop_requested && (
                              <span className="text-[10px] text-amber-300">⏳ ждёт флэт</span>
                            )}
                          </div>
                        ) : (
                          <span className="text-zinc-600">нет в bots</span>
                        )}
                      </TableCell>
                      <TableCell>
                        {bot?.position ? (
                          <Badge variant={bot.position.direction === "LONG" ? "default" : "destructive"} className="text-[10px]">
                            {bot.position.direction}
                          </Badge>
                        ) : (
                          <span className="text-zinc-600">—</span>
                        )}
                      </TableCell>
                      <TableCell>
                        {bot ? (
                          <div className="flex gap-1">
                            {bot.is_running ? (
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={busyBot === bot.symbol}
                                onClick={() => void handleBotAction(bot.symbol, "stop")}
                              >
                                {busyBot === bot.symbol ? <RefreshCw className="w-3 h-3 mr-1 animate-spin" /> : null}
                                Стоп
                              </Button>
                            ) : (
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={busyBot === bot.symbol}
                                onClick={() => void handleBotAction(bot.symbol, "start")}
                              >
                                {busyBot === bot.symbol ? <RefreshCw className="w-3 h-3 mr-1 animate-spin" /> : null}
                                Старт
                              </Button>
                            )}
                          </div>
                        ) : (
                          <span className="text-zinc-600 text-xs">—</span>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}

        <details className="rounded-lg border border-zinc-800 bg-zinc-950/40 px-3 py-2 text-xs text-zinc-400">
          <summary className="cursor-pointer text-zinc-300">Как считается балл (0–100)</summary>
          <div className="mt-2 space-y-1">
            <div>• балл = 100 × сила × чистота, где считается только последние 12 часов (3 закрытых 4h-бара);</div>
            <div>• сила = |ход за 12ч| / ATR: ход на 1 ATR и больше = максимум; ATR — знаменатель «шума», а не бонус за волатильность;</div>
            <div>• чистота = |итоговый ход| / сумма всех движений внутри окна (0..1): 100% = без откатов, низкая = пила;</div>
            <div>• наклон EMA20 за 40 часов больше не участвует: он держал балл высоким ещё 1–2 дня после окончания движения;</div>
            <div>• состояние бота (запущен/остановлен, позиция) в балл не входит;</div>
            <div className="pt-1 text-zinc-500">
              Это рекомендательная эвристика для сортировки, а не сигнал к входу. Она не влияет на решения ботов.
            </div>
          </div>
        </details>
      </CardContent>
    </Card>
  );
}
