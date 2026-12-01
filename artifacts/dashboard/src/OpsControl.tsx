import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "./components/ui/card";
import { Badge } from "./components/ui/badge";
import { Button } from "./components/ui/button";
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from "./components/ui/table";
import { fmtKyiv, fmtKyivShort } from "./lib/kyivTime";
import {
  Activity, AlertTriangle, Ban, CheckCircle2, Link2, RefreshCw, Wallet,
} from "lucide-react";

/**
 * Страница «Контроль» — только чтение.
 *
 * Данные отдаёт отдельный read-only сервис `ops/ops_server.py` через прокси
 * vite (`/ops-api` → `/ops`). Никаких запросов к Binance: снапшот собирается
 * из gate-файлов, state_live_*.json, data/*.csv/json, bot_live.db и
 * events.log. api-server и боты не участвуют.
 */
const OPS_URL = "/ops-api/summary";
const REFRESH_MS = 15_000;

type Level = "ok" | "info" | "warn" | "crit";

interface OpsWeight {
  used: number;
  limit: number;
  ratio: number;
  status: Level;
  fresh_files: number;
  stale_files: number;
  newest_file: string | null;
}

interface OpsBan {
  active: boolean;
  until: string | null;
  last_event: string | null;
  last_event_age_sec: number | null;
}

interface OpsStaleBot {
  symbol: string;
  age_sec: number | null;
  level: Level;
}

interface OpsBots {
  total: number;
  running: number;
  armed: number;
  open_positions: number;
  stale_heartbeats: number;
  stale: OpsStaleBot[];
  db_ok: boolean;
}

interface OpsQuant {
  last_row: string | null;
  active_locks: number;
  locked: Array<{ symbol: string; time: string; indicators: string[]; recover_until: string | null }>;
}

interface OpsFile {
  name: string;
  age_sec: number | null;
  status: Level;
  missing: boolean;
  event_driven?: boolean;
}

interface OpsHealth {
  status: Level;
  weight: OpsWeight;
  ban: OpsBan;
  bots: OpsBots;
  quant: OpsQuant;
  files: OpsFile[];
  warnings: OpsWarning[];
}

interface OpsWarning {
  level: Level;
  area: string;
  message: string;
}

interface OpsChainRow {
  symbol: string;
  depth: number;
  step: number;
  direction: string;
  qty: number;
  entry: number;
  price: number;
  notional_usd: number;
  unrealized_usd: number;
  debt_usd: number | null;
  debt_pct_wallet: number | null;
  age_sec: number | null;
  level: Level;
  debt_known: boolean;
}

interface OpsChains {
  summary: {
    chains: number;
    depth_ge4: number;
    sum_notional_usd: number;
    sum_unrealized_usd: number;
    wallet_usd: number | null;
    debt_usd: number;
    debt_pct_wallet: number | null;
    total_debt_usd: number;
    total_debt_level: Level;
    thresholds: {
      chain_debt_warn_pct: number;
      chain_debt_crit_pct: number;
      chain_debt_warn_usd: number;
      chain_debt_crit_usd: number;
      total_debt_warn_pct: number;
      total_debt_crit_pct: number;
      total_debt_warn_usd: number | null;
      total_debt_crit_usd: number | null;
    };
    income_complete: boolean | null;
    income_covered_from: string | null;
    snapshot_ts: string | null;
    entries_matched: number;
    entries_total: number;
    missing_debt: number;
  };
  top: OpsChainRow[];
  warnings: OpsWarning[];
  status: Level;
}

interface OpsMoneyRow {
  date: string;
  realized: number;
  commission: number;
  funding: number;
  net: number;
  wallet: number | null;
}

interface OpsMoney {
  rows: OpsMoneyRow[];
  last: OpsMoneyRow | null;
  totals: {
    all_days: number;
    total_net_usd: number;
    net7_usd: number;
    worst_day: OpsMoneyRow | null;
  };
  thresholds: { warn: number; crit: number };
  warnings: OpsWarning[];
  status: Level;
}

interface OpsEvent {
  ts: string;
  epoch: number | null;
  level: Level;
  source: string;
  symbol: string;
  kind: string;
  text: string;
}

interface OpsSummary {
  generated_at: string;
  root: string;
  status: Level;
  cache_age_sec: number;
  health: OpsHealth;
  chains: OpsChains;
  money: OpsMoney;
  events: OpsEvent[];
  warnings: OpsWarning[];
}

// ── Цвета уровней ────────────────────────────────────────────────────────────

const LEVEL_BADGE: Record<Level, string> = {
  ok: "border-emerald-700 bg-emerald-950/50 text-emerald-300",
  info: "border-zinc-700 bg-zinc-800 text-zinc-300",
  warn: "border-amber-700 bg-amber-950/50 text-amber-300",
  crit: "border-red-700 bg-red-950/50 text-red-300",
};

const LEVEL_ROW: Record<Level, string> = {
  ok: "",
  info: "",
  warn: "bg-amber-950/20",
  crit: "bg-red-950/30",
};

const LEVEL_TEXT: Record<Level, string> = {
  ok: "text-emerald-400",
  info: "text-zinc-400",
  warn: "text-amber-300",
  crit: "text-red-400",
};

function LevelBadge({ level, children }: { level: Level; children?: ReactNode }) {
  return (
    <Badge variant="outline" className={LEVEL_BADGE[level]}>
      {children ?? level.toUpperCase()}
    </Badge>
  );
}

// ── Форматирование ───────────────────────────────────────────────────────────

function usd(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(digits)}`;
}

function fmtMoney(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `$${usd(value, 2)}`;
}

function age(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value < 90) return `${Math.round(value)} с`;
  if (value < 90 * 60) return `${Math.round(value / 60)} мин`;
  return `${(value / 3600).toFixed(1)} ч`;
}

function num(value: number | null | undefined, digits = 4): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return value.toFixed(digits);
}

// ── Панели ───────────────────────────────────────────────────────────────────

function HealthPanel({ health }: { health: OpsHealth }) {
  const w = health.weight;
  const ratio = Math.min(1, Math.max(0, w.ratio));
  const barColor = w.status === "crit" ? "bg-red-500" : w.status === "warn" ? "bg-amber-400" : "bg-emerald-500";
  return (
    <Card className="border border-zinc-800 bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="flex items-center gap-2 text-base text-zinc-200">
          <Activity className="h-4 w-4" /> Здоровье
        </CardTitle>
        <LevelBadge level={health.status} />
      </CardHeader>
      <CardContent className="space-y-4">
        <div>
          <div className="mb-1 flex items-center justify-between text-xs text-zinc-400">
            <span>Binance weight 1m</span>
            <span className={LEVEL_TEXT[w.status]}>
              {w.used}/{w.limit} ({Math.round(w.ratio * 100)}%) · fresh {w.fresh_files}, stale {w.stale_files}
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded bg-zinc-800">
            <div className={`h-full ${barColor}`} style={{ width: `${ratio * 100}%` }} />
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
          <div className="rounded-md border border-zinc-800 bg-zinc-950/40 p-2">
            <div className="text-zinc-500">Боты</div>
            <div className="text-lg font-semibold text-zinc-200">{health.bots.running}</div>
            <div className="text-zinc-500">из {health.bots.total} · позиций {health.bots.open_positions}</div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-950/40 p-2">
            <div className="text-zinc-500">Heartbeat</div>
            <div className={`text-lg font-semibold ${health.bots.stale_heartbeats ? "text-amber-300" : "text-emerald-400"}`}>
              {health.bots.stale_heartbeats}
            </div>
            <div className="text-zinc-500">старше 120 с</div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-950/40 p-2">
            <div className="text-zinc-500">Бан Binance</div>
            <div className={`text-lg font-semibold ${health.ban.active ? "text-red-400" : "text-emerald-400"}`}>
              {health.ban.active ? "АКТИВЕН" : "нет"}
            </div>
            <div className="text-zinc-500">
              {health.ban.active
                ? `до ${fmtKyiv(health.ban.until)}`
                : `последний: ${health.ban.last_event ? fmtKyivShort(health.ban.last_event) : "—"}`}
            </div>
          </div>
          <div className="rounded-md border border-zinc-800 bg-zinc-950/40 p-2">
            <div className="text-zinc-500">Quant locks</div>
            <div className={`text-lg font-semibold ${health.quant.active_locks ? "text-amber-300" : "text-emerald-400"}`}>
              {health.quant.active_locks}
            </div>
            <div className="text-zinc-500">статус {health.quant.last_row ? fmtKyivShort(health.quant.last_row) : "—"}</div>
          </div>
        </div>

        {health.bots.stale.length > 0 && (
          <div className="text-xs text-amber-300">
            Нет heartbeat: {health.bots.stale.map((b) => `${b.symbol} (${age(b.age_sec)})`).join(", ")}
          </div>
        )}
        {health.quant.locked.length > 0 && (
          <div className="text-xs text-amber-300">
            Заблокированы: {health.quant.locked.map((l) => `${l.symbol}${l.indicators.length ? ` [${l.indicators.join(",")}]` : ""}`).join(", ")}
          </div>
        )}

        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="text-xs">Файл</TableHead>
                <TableHead className="text-right text-xs">Возраст</TableHead>
                <TableHead className="text-right text-xs">Статус</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {health.files.map((f) => (
                <TableRow key={f.name} className={LEVEL_ROW[f.status]}>
                  <TableCell className="font-mono text-xs text-zinc-300">{f.name}</TableCell>
                  <TableCell className="text-right text-xs text-zinc-400">
                    {f.missing ? "нет файла" : age(f.age_sec)}
                    {f.event_driven ? " (по событию)" : ""}
                  </TableCell>
                  <TableCell className="text-right">
                    <LevelBadge level={f.status} />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>
  );
}

function ChainsPanel({ chains }: { chains: OpsChains }) {
  const s = chains.summary;
  return (
    <Card className="border border-zinc-800 bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="flex items-center gap-2 text-base text-zinc-200">
          <Link2 className="h-4 w-4" /> Цепочки
        </CardTitle>
        <LevelBadge level={chains.status} />
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-3 lg:grid-cols-6">
          <Stat label="Цепочек" value={String(s.chains)} />
          <Stat label="Глубина ≥ 4" value={String(s.depth_ge4)} />
          <Stat label="Нотионал" value={`$${num(s.sum_notional_usd, 2)}`} />
          <Stat label="uPnL" value={fmtMoney(s.sum_unrealized_usd)} className={LEVEL_TEXT[s.sum_unrealized_usd < 0 ? "warn" : "ok"]} />
          <Stat label="Кошелёк" value={s.wallet_usd === null ? "—" : `$${num(s.wallet_usd, 2)}`} />
          <Stat
            label="Долг income"
            value={`${fmtMoney(s.debt_usd)}${s.debt_pct_wallet === null ? "" : ` (${num(s.debt_pct_wallet, 1)}%)`}`}
            className={LEVEL_TEXT[s.total_debt_level]}
          />
        </div>
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-zinc-500">
          <span>снимок: {s.snapshot_ts ? fmtKyiv(s.snapshot_ts) : "—"}</span>
          <span>income покрыт с: {s.income_covered_from ? fmtKyivShort(s.income_covered_from) : "—"}</span>
          <span className={s.income_complete === false ? "text-amber-300" : ""}>
            income {s.income_complete === null ? "—" : s.income_complete ? "полный" : "неполный"}
          </span>
          <span>
            входы найдены: {s.entries_matched}/{s.entries_total}
            {s.missing_debt ? ` · без долга: ${s.missing_debt}` : ""}
          </span>
        </div>

        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="text-xs">Топ-10 худших</TableHead>
                <TableHead className="text-right text-xs">Глубина</TableHead>
                <TableHead className="text-xs">Сторона</TableHead>
                <TableHead className="text-right text-xs">Нотионал</TableHead>
                <TableHead className="text-right text-xs">uPnL</TableHead>
                <TableHead className="text-right text-xs">Долг</TableHead>
                <TableHead className="text-right text-xs">Возраст</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {chains.top.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={7} className="text-center text-xs text-zinc-500">
                    Нет открытых цепочек.
                  </TableCell>
                </TableRow>
              ) : chains.top.map((r) => (
                <TableRow key={r.symbol} className={LEVEL_ROW[r.level]}>
                  <TableCell className="text-xs font-semibold text-zinc-200">
                    {r.symbol}
                    {r.level !== "ok" && <div className="ml-2 inline-block align-middle"><LevelBadge level={r.level} /></div>}
                  </TableCell>
                  <TableCell className={`text-right text-xs ${r.depth >= 6 ? "text-red-400" : r.depth >= 5 ? "text-amber-300" : "text-zinc-300"}`}>
                    {r.depth}
                  </TableCell>
                  <TableCell className="text-xs text-zinc-400">{r.direction}</TableCell>
                  <TableCell className="text-right text-xs text-zinc-300">${num(r.notional_usd, 2)}</TableCell>
                  <TableCell className={`text-right text-xs ${r.unrealized_usd < 0 ? "text-amber-300" : "text-emerald-400"}`}>
                    {usd(r.unrealized_usd)}
                  </TableCell>
                  <TableCell className={`text-right text-xs ${r.debt_usd === null ? "text-zinc-500" : r.debt_pct_wallet !== null && r.debt_pct_wallet <= -s.thresholds.chain_debt_crit_pct ? "text-red-400" : r.debt_pct_wallet !== null && r.debt_pct_wallet <= -s.thresholds.chain_debt_warn_pct ? "text-amber-300" : "text-zinc-300"}`}>
                    {r.debt_known
                      ? `${usd(r.debt_usd)}${r.debt_pct_wallet === null ? "" : ` (${num(r.debt_pct_wallet, 1)}%)`}`
                      : "нет данных"}
                  </TableCell>
                  <TableCell className="text-right text-xs text-zinc-500">{age(r.age_sec)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>
  );
}

function TotalDebtCard({ chains }: { chains: OpsChains }) {
  const s = chains.summary;
  const th = s.thresholds;
  const pct = s.debt_pct_wallet;
  return (
    <Card className="border border-zinc-800 bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="flex items-center gap-2 text-base text-zinc-200">
          <Wallet className="h-4 w-4" /> Суммарный долг цепочек
        </CardTitle>
        <LevelBadge level={s.total_debt_level} />
      </CardHeader>
      <CardContent className="space-y-2">
        <div className="flex flex-wrap items-baseline gap-2">
          <span className={`text-2xl font-semibold ${LEVEL_TEXT[s.total_debt_level]}`}>
            {fmtMoney(s.total_debt_usd)}
          </span>
          <span className="text-xs text-zinc-500">
            {pct === null ? "кошелёк неизвестен" : `${num(pct, 1)}% кошелька`}
            {s.wallet_usd === null ? "" : ` · кошелёк $${num(s.wallet_usd, 2)}`}
          </span>
        </div>
        <div className="text-xs text-zinc-500">
          суммарный долг: warn ≤ −{num(th.total_debt_warn_pct, 0)}% · crit ≤ −{num(th.total_debt_crit_pct, 0)}%
          {th.total_debt_warn_usd === null ? "" : ` (${usd(th.total_debt_warn_usd)} / ${usd(th.total_debt_crit_usd)})`}
        </div>
        <div className="text-xs text-zinc-500">
          одна цепочка: warn ≤ −{num(th.chain_debt_warn_pct, 0)}% · crit ≤ −{num(th.chain_debt_crit_pct, 0)}%
          {" "}({usd(th.chain_debt_warn_usd)} / {usd(th.chain_debt_crit_usd)})
        </div>
      </CardContent>
    </Card>
  );
}

function MoneyPanel({ money }: { money: OpsMoney }) {
  const rows = money.rows;
  const maxAbs = Math.max(1, ...rows.map((r) => Math.abs(r.net)));
  return (
    <Card className="border border-zinc-800 bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="flex items-center gap-2 text-base text-zinc-200">
          <Wallet className="h-4 w-4" /> Деньги
        </CardTitle>
        <LevelBadge level={money.status} />
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
          <Stat label="Последний день" value={money.last ? fmtMoney(money.last.net) : "—"} className={money.last ? LEVEL_TEXT[money.status] : ""} />
          <Stat label="Net 7 дней" value={fmtMoney(money.totals.net7_usd)} className={LEVEL_TEXT[money.totals.net7_usd < 0 ? "warn" : "ok"]} />
          <Stat label="Net всего" value={fmtMoney(money.totals.total_net_usd)} className={LEVEL_TEXT[money.totals.total_net_usd < 0 ? "warn" : "ok"]} />
          <Stat label="Худший день" value={money.totals.worst_day ? `${money.totals.worst_day.date} ${fmtMoney(money.totals.worst_day.net)}` : "—"} className="text-red-400" />
        </div>
        <div className="text-xs text-zinc-500">
          пороги: warn ≤ {money.thresholds.warn.toFixed(2)} · crit ≤ {money.thresholds.crit.toFixed(2)} USD/день
        </div>
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="text-xs">Дата</TableHead>
                <TableHead className="text-right text-xs">Realized</TableHead>
                <TableHead className="text-right text-xs">Комиссия</TableHead>
                <TableHead className="text-right text-xs">Funding</TableHead>
                <TableHead className="text-right text-xs">Net</TableHead>
                <TableHead className="w-40 text-xs">Динамика</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={6} className="text-center text-xs text-zinc-500">Нет данных.</TableCell>
                </TableRow>
              ) : rows.map((r) => {
                const level: Level = r.net <= money.thresholds.crit ? "crit" : r.net <= money.thresholds.warn ? "warn" : "ok";
                const width = Math.round((Math.abs(r.net) / maxAbs) * 100);
                return (
                  <TableRow key={r.date} className={LEVEL_ROW[level]}>
                    <TableCell className="text-xs text-zinc-300">{r.date}</TableCell>
                    <TableCell className="text-right text-xs text-zinc-400">{usd(r.realized)}</TableCell>
                    <TableCell className="text-right text-xs text-zinc-400">{usd(r.commission)}</TableCell>
                    <TableCell className="text-right text-xs text-zinc-400">{usd(r.funding)}</TableCell>
                    <TableCell className={`text-right text-xs font-semibold ${LEVEL_TEXT[level]}`}>{fmtMoney(r.net)}</TableCell>
                    <TableCell>
                      <div className="flex h-2 w-full items-center rounded bg-zinc-800">
                        <div
                          className={`h-full rounded ${r.net < 0 ? "bg-red-500" : "bg-emerald-500"}`}
                          style={{ width: `${width}%` }}
                        />
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>
  );
}

function EventsPanel({ events }: { events: OpsEvent[] }) {
  const [filter, setFilter] = useState<"all" | "warn" | "crit">("all");
  const shown = useMemo(() => {
    if (filter === "all") return events;
    if (filter === "crit") return events.filter((e) => e.level === "crit");
    return events.filter((e) => e.level === "warn" || e.level === "crit");
  }, [events, filter]);
  const counts = useMemo(() => ({
    all: events.length,
    warn: events.filter((e) => e.level === "warn" || e.level === "crit").length,
    crit: events.filter((e) => e.level === "crit").length,
  }), [events]);

  return (
    <Card className="border border-zinc-800 bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="flex items-center gap-2 text-base text-zinc-200">
          <AlertTriangle className="h-4 w-4" /> Лента событий
        </CardTitle>
        <div className="flex gap-1">
          {(["all", "warn", "crit"] as const).map((f) => (
            <Button
              key={f}
              size="sm"
              variant={filter === f ? "default" : "outline"}
              className="h-7 px-2 text-xs"
              onClick={() => setFilter(f)}
            >
              {f === "all" ? "Все" : f === "warn" ? "Важные" : "Критичные"} ({counts[f]})
            </Button>
          ))}
        </div>
      </CardHeader>
      <CardContent>
        {shown.length === 0 ? (
          <p className="text-xs text-zinc-500">Событий нет.</p>
        ) : (
          <div className="max-h-[520px] space-y-1 overflow-y-auto pr-1">
            {shown.map((e, idx) => (
              <div
                key={`${e.ts}-${e.kind}-${idx}`}
                className={`flex flex-wrap items-baseline gap-x-2 gap-y-0.5 rounded border border-zinc-800 px-2 py-1 text-xs ${LEVEL_ROW[e.level]}`}
              >
                <span className="font-mono text-zinc-500">{fmtKyiv(e.ts)}</span>
                <Badge variant="outline" className={LEVEL_BADGE[e.level]}>{e.kind}</Badge>
                <span className="font-semibold text-zinc-300">{e.symbol}</span>
                <span className="break-all text-zinc-400">{e.text}</span>
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function Stat({ label, value, className = "" }: { label: string; value: string; className?: string }) {
  return (
    <div className="rounded-md border border-zinc-800 bg-zinc-950/40 p-2">
      <div className="text-zinc-500">{label}</div>
      <div className={`text-sm font-semibold ${className || "text-zinc-200"}`}>{value}</div>
    </div>
  );
}

// ── Главный компонент ───────────────────────────────────────────────────────

export default function OpsControl() {
  const [data, setData] = useState<OpsSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const r = await fetch(OPS_URL, { headers: { Accept: "application/json" } });
      if (!r.ok) throw new Error(`ops ${r.status}`);
      const json = (await r.json()) as OpsSummary;
      setData(json);
      setError(null);
      setUpdatedAt(new Date());
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => clearInterval(timer);
  }, [load]);

  const status: Level = data ? data.status : error ? "crit" : "info";
  const warnings = data?.warnings ?? [];
  const crit = warnings.filter((w) => w.level === "crit");
  const warn = warnings.filter((w) => w.level === "warn");

  return (
    <div className="space-y-4">
      <div className={`flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 ${
        status === "crit"
          ? "border-red-700 bg-red-950/40 text-red-300"
          : status === "warn"
            ? "border-amber-700 bg-amber-950/30 text-amber-300"
            : "border-zinc-700 bg-zinc-900 text-zinc-300"
      }`}>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          {status === "ok" || status === "info"
            ? <CheckCircle2 className="h-4 w-4" />
            : status === "warn"
              ? <AlertTriangle className="h-4 w-4" />
              : <Ban className="h-4 w-4" />}
          <span className="font-semibold">
            {status === "ok" ? "Всё в норме" : status === "warn" ? "Есть предупреждения" : "Критично"}
          </span>
          {data && (
            <span className="text-xs opacity-80">
              обновлено {fmtKyiv(data.generated_at)}
              {data.cache_age_sec ? ` · кеш ${data.cache_age_sec.toFixed(0)} с` : ""}
              {" · "}{data.root}
            </span>
          )}
          {error && <span className="text-xs">ошибка: {error}</span>}
        </div>
        <div className="flex items-center gap-2">
          {updatedAt && <span className="text-xs opacity-60">опрос {updatedAt.toLocaleTimeString()}</span>}
          <Button size="sm" variant="outline" className="h-7 px-2" onClick={load} disabled={loading}>
            <RefreshCw className={`mr-1 h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} /> Обновить
          </Button>
        </div>
      </div>

      {warnings.length > 0 && (
        <div className="space-y-1 rounded-md border border-zinc-800 bg-zinc-900 p-2 text-xs">
          <div className="mb-1 font-semibold text-zinc-300">
            Предупреждения: {crit.length} crit · {warn.length} warn
          </div>
          {warnings.map((w, i) => (
            <div key={`${w.area}-${i}`} className={`flex items-baseline gap-2 ${LEVEL_TEXT[w.level]}`}>
              <LevelBadge level={w.level} />
              <span className="text-zinc-500">[{w.area}]</span>
              <span className="text-zinc-300">{w.message}</span>
            </div>
          ))}
        </div>
      )}

      {!data ? (
        <Card className="border border-zinc-800 bg-zinc-900">
          <CardContent className="py-8 text-center text-sm text-zinc-500">
            {error
              ? `Нет данных: ${error}. Проверьте, запущен ли ops-сервис (127.0.0.1:5013).`
              : "Загрузка снапшота…"}
          </CardContent>
        </Card>
      ) : (
        <>
          <div className="grid gap-4 xl:grid-cols-2">
            <HealthPanel health={data.health} />
            <ChainsPanel chains={data.chains} />
            <TotalDebtCard chains={data.chains} />
          </div>
          <MoneyPanel money={data.money} />
          <EventsPanel events={data.events} />
        </>
      )}
    </div>
  );
}
