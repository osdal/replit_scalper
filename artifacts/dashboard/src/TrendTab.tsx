import { useCallback, useEffect, useMemo, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "./components/ui/card";
import { Badge } from "./components/ui/badge";
import { Button } from "./components/ui/button";
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from "./components/ui/table";
import { Activity, AlertTriangle, RefreshCw } from "lucide-react";
import {
  fetchTrend,
  type TrendAutoModeConfig,
  type TrendDecision,
  type TrendResponse,
  type TrendSymbolView,
} from "./hooks/useApi";

interface TrendBotView {
  symbol: string;
  is_running: boolean;
  mode?: string;
  position?: { direction?: string } | null;
}

interface Props {
  bots?: TrendBotView[];
  loading?: boolean;
}

type SortKey = "abs_score" | "score" | "strength" | "reversal" | "symbol";
type FilterKey = "all" | "trend" | "reversal" | "flat" | "auto_start" | "auto_stop";

function fmtNum(value: unknown, digits = 2): string {
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return "—";
  return n.toFixed(digits);
}

function fmtSigned(value: unknown, digits = 2): string {
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return "—";
  return `${n >= 0 ? "+" : ""}${n.toFixed(digits)}`;
}

function fmtAge(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(sec)) return "—";
  if (sec < 60) return `${Math.round(sec)} с`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec - m * 60);
  return `${m} м ${s} с`;
}

function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function trendBadge(trend: string): string {
  const t = String(trend || "").toUpperCase();
  if (t === "STRONG_UP") return "border-emerald-500/50 bg-emerald-500/20 text-emerald-200";
  if (t === "WEAK_UP") return "border-emerald-500/30 bg-emerald-500/10 text-emerald-300";
  if (t === "STRONG_DOWN") return "border-rose-500/50 bg-rose-500/20 text-rose-200";
  if (t === "WEAK_DOWN") return "border-rose-500/30 bg-rose-500/10 text-rose-300";
  return "border-zinc-600 bg-zinc-800 text-zinc-300";
}

function recBadge(rec: string): string {
  const r = String(rec || "").toUpperCase();
  if (r === "TREND_LONG") return "border-emerald-500/50 bg-emerald-500/15 text-emerald-300";
  if (r === "TREND_SHORT") return "border-rose-500/50 bg-rose-500/15 text-rose-300";
  if (r === "WATCH_REVERSAL") return "border-amber-500/50 bg-amber-500/15 text-amber-300";
  return "border-zinc-600 bg-zinc-800 text-zinc-400";
}

function scoreCls(score: number): string {
  if (score >= 50) return "text-emerald-300";
  if (score <= -50) return "text-rose-300";
  if (score > 0) return "text-emerald-200/80";
  if (score < 0) return "text-rose-200/80";
  return "text-zinc-300";
}

function revCls(prob: number): string {
  if (prob >= 60) return "text-rose-300";
  if (prob >= 40) return "text-amber-300";
  return "text-zinc-300";
}

function matchesAutoStart(d: TrendDecision, cfg: TrendAutoModeConfig): boolean {
  if (d.preliminary) return false;
  const trend = String(d.trend || "").toUpperCase();
  const rec = String(d.recommendation || "").toUpperCase();
  if (!cfg.allowed_recommendations.includes(rec)) return false;
  if (!cfg.allowed_trends.includes(trend)) return false;
  const trendSide = trend.endsWith("_UP") ? "LONG" : trend.endsWith("_DOWN") ? "SHORT" : null;
  const recSide = rec === "TREND_LONG" ? "LONG" : rec === "TREND_SHORT" ? "SHORT" : null;
  if (!trendSide || !recSide || trendSide !== recSide) return false;
  const score = Number(d.trend_score);
  const strength = Number(d.trend_strength);
  const reversal = Number(d.reversal_probability);
  if (!Number.isFinite(score) || !Number.isFinite(strength) || !Number.isFinite(reversal)) {
    return false;
  }
  if (recSide === "LONG" ? score < cfg.start_score : score > -cfg.start_score) return false;
  if (strength < cfg.start_min_strength) return false;
  if (!(reversal < cfg.start_max_reversal)) return false;
  return true;
}

function stopReason(d: TrendDecision, cfg: TrendAutoModeConfig): string | null {
  if (d.preliminary) return null;
  const trend = String(d.trend || "").toUpperCase();
  const rec = String(d.recommendation || "").toUpperCase();
  const score = Number(d.trend_score);
  const reversal = Number(d.reversal_probability);
  const reasons: string[] = [];
  if (trend === "FLAT") reasons.push("FLAT");
  if (rec === "NO_TRADE" || rec === "WATCH_REVERSAL") reasons.push(rec);
  if (Number.isFinite(score) && Math.abs(score) < cfg.stop_score) reasons.push(`|score|<${cfg.stop_score}`);
  if (Number.isFinite(reversal) && reversal >= cfg.stop_max_reversal) {
    reasons.push(`rev≥${cfg.stop_max_reversal}`);
  }
  return reasons.length > 0 ? reasons.join(", ") : null;
}

function SignalChips({ signals, limit = 5 }: { signals?: string[]; limit?: number }) {
  const list = Array.isArray(signals) ? signals : [];
  if (list.length === 0) return <span className="text-zinc-600">—</span>;
  const shown = list.slice(0, limit);
  const rest = list.length - shown.length;
  return (
    <div className="flex max-w-[340px] flex-wrap gap-1" title={list.join(" · ")}>
      {shown.map((s, i) => (
        <span
          key={`${s}-${i}`}
          className="rounded border border-zinc-700 bg-zinc-800/70 px-1.5 py-0.5 text-[10px] leading-tight text-zinc-300"
        >
          {s}
        </span>
      ))}
      {rest > 0 && (
        <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-500">+{rest}</span>
      )}
    </div>
  );
}

function MetaCell({ meta }: { meta?: Record<string, unknown> }) {
  if (!meta || typeof meta !== "object") return <span className="text-zinc-600">—</span>;
  const price = Number(meta.price);
  const adx = Number(meta.adx);
  const atr = Number(meta.atr_pct);
  const vwap = Number(meta.vwap_diff_pct);
  const oi1 = Number(meta.oi_change_pct_1h);
  const oi4 = Number(meta.oi_change_pct_4h);
  const funding = Number(meta.funding_rate);
  const structure = String(meta.structure ?? "—");
  return (
    <div className="space-y-0.5 font-mono text-[11px] leading-tight text-zinc-400">
      <div>
        <span className="text-zinc-500">px</span>{" "}
        <span className="text-zinc-200">{Number.isFinite(price) ? price : "—"}</span>
        <span className="ml-2 text-zinc-500">ADX</span>{" "}
        <span className="text-zinc-200">{Number.isFinite(adx) ? adx.toFixed(1) : "—"}</span>
      </div>
      <div>
        <span className="text-zinc-500">ATR%</span>{" "}
        <span className="text-zinc-200">{Number.isFinite(atr) ? atr.toFixed(3) : "—"}</span>
        <span className="ml-2 text-zinc-500">VWAP</span>{" "}
        <span className={Number.isFinite(vwap) && vwap >= 0 ? "text-emerald-300" : "text-rose-300"}>
          {Number.isFinite(vwap) ? `${fmtSigned(vwap, 2)}%` : "—"}
        </span>
      </div>
      <div>
        <span className="text-zinc-500">OI 1h/4h</span>{" "}
        <span>{Number.isFinite(oi1) ? `${fmtSigned(oi1, 2)}%` : "—"}</span>
        <span className="text-zinc-600"> / </span>
        <span>{Number.isFinite(oi4) ? `${fmtSigned(oi4, 2)}%` : "—"}</span>
      </div>
      <div>
        <span className="text-zinc-500">fund</span>{" "}
        <span>{Number.isFinite(funding) ? `${(funding * 100).toFixed(4)}%` : "—"}</span>
        <span className="ml-2 text-zinc-500">struct</span>{" "}
        <span className="text-zinc-200">{structure}</span>
      </div>
    </div>
  );
}

/**
 * Вкладка «Тренд» — только отображение снимка trend-сервиса.
 * Ничего не запускает и не останавливает: в ручном режиме это справочная
 * панель, в авто-режиме решения принимает серверный autoModeTick по тому же
 * снимку (пороги auto_mode показаны в шапке).
 */
export default function TrendTab({ bots = [], loading: extLoading = false }: Props) {
  const [data, setData] = useState<TrendResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<FilterKey>("all");
  const [sortKey, setSortKey] = useState<SortKey>("abs_score");
  const [query, setQuery] = useState("");

  const load = useCallback(async (manual = false) => {
    if (manual) setRefreshing(true);
    try {
      const res = await fetchTrend();
      setData(res);
      setError(null);
    } catch (e) {
      // Не затираем последний удачный снимок при временной ошибке сети.
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
      if (manual) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const id = setInterval(() => { void load(); }, 15_000);
    return () => clearInterval(id);
  }, [load]);

  const botBySymbol = useMemo(() => {
    const map = new Map<string, TrendBotView>();
    for (const b of bots) map.set(String(b.symbol || "").toUpperCase(), b);
    return map;
  }, [bots]);

  const cfg: TrendAutoModeConfig = data?.auto_mode ?? {
    start_score: 50,
    start_min_strength: 40,
    start_max_reversal: 60,
    stop_score: 20,
    stop_max_reversal: 60,
    allowed_trends: ["STRONG_UP", "STRONG_DOWN"],
    allowed_recommendations: ["TREND_LONG", "TREND_SHORT"],
  };

  const rows = useMemo(() => {
    const symbols = data?.symbols ?? {};
    const q = query.trim().toUpperCase();
    const items = Object.entries(symbols).map(([key, value]) => {
      const d: TrendSymbolView = { ...value, symbol: value.symbol || key };
      const start = matchesAutoStart(d, cfg);
      const stop = stopReason(d, cfg);
      return { d, start, stop };
    }).filter(({ d, start, stop }) => {
      if (q && !d.symbol.toUpperCase().includes(q)) return false;
      if (filter === "trend") {
        const t = String(d.trend || "").toUpperCase();
        return t.startsWith("STRONG_") || t.startsWith("WEAK_");
      }
      if (filter === "reversal") {
        return d.reversal_probability >= cfg.start_max_reversal
          || String(d.recommendation || "").toUpperCase() === "WATCH_REVERSAL";
      }
      if (filter === "flat") {
        const t = String(d.trend || "").toUpperCase();
        return t === "FLAT" || String(d.recommendation || "").toUpperCase() === "NO_TRADE";
      }
      if (filter === "auto_start") return start;
      if (filter === "auto_stop") return !!stop;
      return true;
    });

    items.sort((a, b) => {
      const da = a.d;
      const db = b.d;
      if (sortKey === "abs_score") {
        return Math.abs(db.trend_score) - Math.abs(da.trend_score)
          || db.trend_strength - da.trend_strength
          || da.symbol.localeCompare(db.symbol);
      }
      if (sortKey === "score") return db.trend_score - da.trend_score || da.symbol.localeCompare(db.symbol);
      if (sortKey === "strength") return db.trend_strength - da.trend_strength || da.symbol.localeCompare(db.symbol);
      if (sortKey === "reversal") {
        return db.reversal_probability - da.reversal_probability || da.symbol.localeCompare(db.symbol);
      }
      return da.symbol.localeCompare(db.symbol);
    });
    return items;
  }, [data, cfg, filter, sortKey, query]);

  const allRows = useMemo(() => Object.values(data?.symbols ?? {}), [data]);
  const counts = useMemo(() => {
    let strongUp = 0;
    let strongDown = 0;
    let weak = 0;
    let flat = 0;
    let revWatch = 0;
    let autoStart = 0;
    for (const d of allRows) {
      const t = String(d.trend || "").toUpperCase();
      if (t === "STRONG_UP") strongUp++;
      else if (t === "STRONG_DOWN") strongDown++;
      else if (t === "WEAK_UP" || t === "WEAK_DOWN") weak++;
      else flat++;
      if (d.reversal_probability >= cfg.start_max_reversal) revWatch++;
      if (matchesAutoStart(d, cfg)) autoStart++;
    }
    return { strongUp, strongDown, weak, flat, revWatch, autoStart };
  }, [allRows, cfg]);

  const warming = data?.warming_symbols ?? [];
  const symbolErrorCount = Object.keys(data?.errors ?? {}).length;
  const globalErrorEntries = Object.entries(data?.global_errors ?? {});
  const usable = !!data?.usable;
  const runtimeSymbols = Object.keys(data?.symbols ?? {}).length;

  return (
    <Card className="border border-zinc-800 bg-zinc-900 text-white">
      <CardHeader className="pb-2">
        <CardTitle className="flex flex-wrap items-center gap-2 text-base text-zinc-200">
          <Activity className="h-4 w-4 text-sky-300" />
          Тренд и вероятность разворота
          <span className="text-xs font-normal text-zinc-500">
            4h основной (закрытые свечи) · early 1h/15m · только отображение
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {data && (
            <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
              data.env === "live" ? "bg-red-600 text-white" : "bg-sky-600/80 text-white"
            }`}>
              {String(data.env || "").toUpperCase()}
            </span>
          )}
          <span className={`rounded-full border px-2 py-0.5 ${
            !data || !data.available
              ? "border-rose-500/40 bg-rose-500/15 text-rose-300"
              : usable
                ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                : "border-amber-500/40 bg-amber-500/15 text-amber-300"
          }`}>
            {!data
              ? "нет данных"
              : !data.available
                ? "снимок не найден"
                : usable
                  ? `ok · возраст ${fmtAge(data.age_sec)}`
                  : `${data.status || "unusable"}${data.stale ? ` · устарел (${fmtAge(data.age_sec)} > ${fmtAge(data.max_age_sec)})` : ""}`}
          </span>
          {data?.updated_at && (
            <span className="text-zinc-500">обновлён: {fmtTime(data.updated_at)}</span>
          )}
          {data && (
            <span className="text-zinc-500">
              символов: {allRows.length} / вселенная {data.universe?.length ?? 0}
              {warming.length > 0 ? ` · прогрев: ${warming.length}` : ""}
              {symbolErrorCount > 0 ? ` · ошибок: ${symbolErrorCount}` : ""}
            </span>
          )}
          <Button
            size="sm"
            variant="outline"
            onClick={() => void load(true)}
            disabled={refreshing || loading || extLoading}
            className="ml-auto h-7 border-zinc-700 text-xs text-zinc-300 hover:bg-zinc-800"
          >
            <RefreshCw className={`mr-1 h-3 w-3 ${refreshing ? "animate-spin" : ""}`} />
            Обновить
          </Button>
        </div>

        {error && (
          <div className="flex items-start gap-2 rounded-md border border-red-800/60 bg-red-950/30 px-3 py-2 text-xs text-red-300">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>Ошибка запроса /api/trend: {error}</span>
          </div>
        )}
        {data && !usable && (
          <div className="flex items-start gap-2 rounded-md border border-amber-700/50 bg-amber-950/20 px-3 py-2 text-xs text-amber-200">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>
              Trend-снимок непригоден: {data.unavailable_reason || data.error || data.status || "нет данных"}.
              {!data.usable && " Авто-режим в этом состоянии не запускает и не останавливает ботов (восстановление открытых позиций сохраняется)."}
            </span>
          </div>
        )}
        {data?.universe_error && (
          <div className="rounded-md border border-amber-700/50 bg-amber-950/20 px-3 py-2 text-xs text-amber-200">
            Ошибка чтения вселенной bots: {data.universe_error}
          </div>
        )}
        {warming.length > 0 && (
          <div className="rounded-md border border-zinc-700 bg-zinc-950/40 px-3 py-2 text-[11px] text-zinc-400">
            Прогреваются (ещё нет расчёта): {warming.slice(0, 12).join(", ")}
            {warming.length > 12 ? ` и ещё ${warming.length - 12}` : ""}
          </div>
        )}
        {globalErrorEntries.length > 0 && (
          <div className="rounded-md border border-amber-800/40 bg-amber-950/10 px-3 py-2 text-[11px] text-amber-200/90">
            {globalErrorEntries.map(([k, v]) => <div key={k}>{k}: {v}</div>)}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <span className="rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-emerald-300">
            strong up: {counts.strongUp}
          </span>
          <span className="rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 text-rose-300">
            strong down: {counts.strongDown}
          </span>
          <span className="rounded-full border border-zinc-600 bg-zinc-800 px-2 py-0.5 text-zinc-300">
            weak: {counts.weak}
          </span>
          <span className="rounded-full border border-zinc-700 bg-zinc-900 px-2 py-0.5 text-zinc-400">
            flat: {counts.flat}
          </span>
          <span className="rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-amber-300">
            reversal ≥ {cfg.start_max_reversal}: {counts.revWatch}
          </span>
          <span className="rounded-full border border-sky-500/40 bg-sky-500/15 px-2 py-0.5 text-sky-300">
            авто-старт: {counts.autoStart}
          </span>
          <span className="text-[11px] text-zinc-500">
            пороги: |score|≥{cfg.start_score} · strength≥{cfg.start_min_strength} · rev&lt;{cfg.start_max_reversal} · стоп |score|&lt;{cfg.stop_score} или rev≥{cfg.stop_max_reversal}
          </span>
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
                <option value="abs_score">по |score| (убывание)</option>
                <option value="score">по score (убывание)</option>
                <option value="strength">по strength (убывание)</option>
                <option value="reversal">по вероятности разворота</option>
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
                <option value="trend">только тренд (strong/weak)</option>
                <option value="reversal">разворот ≥ {cfg.start_max_reversal}</option>
                <option value="flat">flat / no trade</option>
                <option value="auto_start">подходит под авто-старт</option>
                <option value="auto_stop">подходит под авто-стоп</option>
              </select>
            </label>
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="символ…"
              className="w-28 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-zinc-200 placeholder:text-zinc-600 focus:outline-none focus:ring-1 focus:ring-zinc-500"
            />
          </div>
          <div className="text-[11px] text-zinc-500">
            основной блок: только закрытые 4h (preliminary=false) · early: незакрытая 4h + 1h/15m (preliminary=true)
          </div>
        </div>

        {loading && !data ? (
          <div className="py-10 text-center text-sm text-zinc-500">Загрузка trend-снимка…</div>
        ) : !data || !data.available ? (
          <div className="py-10 text-center text-sm text-zinc-500">
            Trend-сервис ещё не записал снимок. Запустите контейнер trend-модуля (см. docker-compose.trend.yml).
          </div>
        ) : rows.length === 0 ? (
          <div className="py-10 text-center text-sm text-zinc-500">
            {runtimeSymbols === 0 ? "Сервис ещё прогревается — расчётов пока нет." : "Нет строк под выбранный фильтр."}
          </div>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-zinc-800">
            <Table className="min-w-[1450px]">
              <TableHeader>
                <TableRow className="border-zinc-800 hover:bg-transparent">
                  <TableHead className="w-8 text-zinc-500">#</TableHead>
                  <TableHead className="text-zinc-400">Символ</TableHead>
                  <TableHead className="text-zinc-400">Тренд / score</TableHead>
                  <TableHead className="text-right text-zinc-400">Сила</TableHead>
                  <TableHead className="text-zinc-400">Разворот</TableHead>
                  <TableHead className="text-zinc-400">Рекомендация</TableHead>
                  <TableHead className="text-zinc-400">Авто</TableHead>
                  <TableHead className="text-zinc-400">Сигналы</TableHead>
                  <TableHead className="text-zinc-400">Метрики (4h)</TableHead>
                  <TableHead className="text-zinc-400">Early (незакр. 4h)</TableHead>
                  <TableHead className="text-zinc-400">Бот</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map(({ d, start, stop }, idx) => {
                  const bot = botBySymbol.get(d.symbol.toUpperCase());
                  const errs = data.errors?.[d.symbol];
                  const early = d.early ?? null;
                  return (
                    <TableRow key={d.symbol} className="border-zinc-800 align-top">
                      <TableCell className="text-xs text-zinc-600">{idx + 1}</TableCell>
                      <TableCell>
                        <div className="font-semibold text-zinc-100">{d.symbol}</div>
                        <div className="mt-0.5 text-[10px] text-zinc-500" title={d.time}>
                          {fmtTime(d.time)}
                        </div>
                        {errs && Object.keys(errs).length > 0 && (
                          <div
                            className="mt-0.5 max-w-[180px] truncate text-[10px] text-amber-400"
                            title={Object.entries(errs).map(([k, v]) => `${k}: ${v}`).join("\n")}
                          >
                            ⚠ {Object.keys(errs).join(", ")}
                          </div>
                        )}
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-1">
                          <span className={`w-fit rounded border px-1.5 py-0.5 text-[10px] font-semibold ${trendBadge(d.trend)}`}>
                            {d.trend}
                          </span>
                          <span className={`font-mono text-sm font-semibold ${scoreCls(d.trend_score)}`}>
                            {d.trend_score >= 0 ? "+" : ""}{fmtNum(d.trend_score, 0)}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell className="text-right font-mono text-sm text-zinc-200">
                        {fmtNum(d.trend_strength, 1)}
                      </TableCell>
                      <TableCell>
                        <div className="font-mono text-sm">
                          <span className={revCls(d.reversal_probability)}>
                            {fmtNum(d.reversal_probability, 0)}%
                          </span>
                          {d.reversal_direction && d.reversal_direction !== "NONE" && (
                            <span className={`ml-1 text-[10px] ${
                              d.reversal_direction === "UP" ? "text-emerald-300" : "text-rose-300"
                            }`}>
                              {d.reversal_direction === "UP" ? "↑" : "↓"} {d.reversal_direction}
                            </span>
                          )}
                        </div>
                      </TableCell>
                      <TableCell>
                        <span className={`inline-block rounded border px-1.5 py-0.5 text-[10px] font-semibold ${recBadge(d.recommendation)}`}>
                          {d.recommendation}
                        </span>
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-1 text-[10px]">
                          {start && (
                            <span className="w-fit rounded border border-emerald-500/40 bg-emerald-500/15 px-1.5 py-0.5 text-emerald-300">
                              старт
                            </span>
                          )}
                          {stop && (
                            <span
                              className="w-fit max-w-[130px] rounded border border-amber-500/40 bg-amber-500/10 px-1.5 py-0.5 text-amber-300"
                              title={stop}
                            >
                              стоп: {stop}
                            </span>
                          )}
                          {!start && !stop && <span className="text-zinc-600">—</span>}
                        </div>
                      </TableCell>
                      <TableCell>
                        <SignalChips signals={d.signals} />
                      </TableCell>
                      <TableCell>
                        <MetaCell meta={d.meta} />
                      </TableCell>
                      <TableCell>
                        {early ? (
                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center gap-1">
                              <span className={`rounded border px-1.5 py-0.5 text-[10px] ${trendBadge(early.trend)}`}>
                                {early.trend}
                              </span>
                              <span className={`font-mono text-[11px] ${scoreCls(early.trend_score)}`}>
                                {early.trend_score >= 0 ? "+" : ""}{fmtNum(early.trend_score, 0)}
                              </span>
                              <span className="rounded bg-zinc-800 px-1 py-0.5 text-[9px] text-zinc-500">
                                preliminary
                              </span>
                            </div>
                            <div className="font-mono text-[10px] text-zinc-400">
                              rev {fmtNum(early.reversal_probability, 0)}%
                              {early.reversal_direction && early.reversal_direction !== "NONE"
                                ? ` ${early.reversal_direction}` : ""}
                              {" · "}
                              <span className="text-zinc-500">{early.recommendation}</span>
                            </div>
                            <SignalChips signals={early.signals} limit={3} />
                          </div>
                        ) : (
                          <span className="text-zinc-600">—</span>
                        )}
                      </TableCell>
                      <TableCell>
                        {bot ? (
                          <div className="flex flex-col gap-0.5 text-[11px]">
                            <span className={bot.is_running ? "text-emerald-300" : "text-zinc-500"}>
                              {bot.is_running ? "● RUNNING" : "○ STOPPED"}
                            </span>
                            {bot.mode && (
                              <span className={bot.mode === "live" ? "text-red-400/80" : "text-zinc-500"}>
                                {String(bot.mode).toUpperCase()}
                              </span>
                            )}
                            {bot.position?.direction && (
                              <Badge
                                variant={bot.position.direction === "LONG" ? "default" : "destructive"}
                                className="w-fit text-[10px]"
                              >
                                {bot.position.direction}
                              </Badge>
                            )}
                          </div>
                        ) : (
                          <span className="text-zinc-600">нет в bots</span>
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
          <summary className="cursor-pointer text-zinc-300">Как устроен модуль и авто-режим</summary>
          <div className="mt-2 space-y-1">
            <div>• вселенная — только символы из таблицы bots (новые подхватываются автоматически без рестарта);</div>
            <div>• данные — публичные Binance USDⓈ-M Futures: klines 4h/1h/15m + WS, OI, long/short ratios, taker ratio, funding, premiumIndex; день VWAP/CVD — 00:00 UTC;</div>
            <div>• основной блок считается только по закрытым 4h-свечам (preliminary=false); early — по незакрытой 4h с подтверждением 1h/15m (preliminary=true) и для авто-решений не используется;</div>
            <div>• авто-старт: recommendation TREND_LONG/TREND_SHORT + trend STRONG_UP/STRONG_DOWN, |score| ≥ {cfg.start_score}, strength ≥ {cfg.start_min_strength}, reversal &lt; {cfg.start_max_reversal};</div>
            <div>• авто-стоп (мягкий, позиция доводится до флэта): FLAT / NO_TRADE / WATCH_REVERSAL, |score| &lt; {cfg.stop_score} или reversal ≥ {cfg.stop_max_reversal};</div>
            <div>• при отсутствии/устаревании снимка или status≠ok авто-режим не стартует и не останавливает ботов, но восстанавливает ботов с открытыми позициями;</div>
            <div className="pt-1 text-zinc-500">
              Эта вкладка ничего не запускает и не останавливает. Ручное управление — кнопками в других вкладках, авто — переключателем «Ручной / Авто» сверху.
            </div>
          </div>
        </details>
      </CardContent>
    </Card>
  );
}
