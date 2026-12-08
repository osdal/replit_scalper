import { useEffect, useRef, useState, Component, ReactNode, type Dispatch, type SetStateAction } from "react";
import { armBot, disarmBot, closeAllLive, fetchDailyLoss, fetchDrawdown, fetchRelayStats, setRelayOnly, updateConfig, fetchTradingStatus, updateGlobalLimits } from "./hooks/useApi";
import { fmtKyivTime } from "./lib/kyivTime";
import { Button } from "./components/ui/button";

// Error boundary to catch render errors in LivePanel
class LivePanelErrorBoundary extends Component<{ children: ReactNode }, { hasError: boolean; error: Error | null }> {
  constructor(props: { children: ReactNode }) {
    super(props);
    this.state = { hasError: false, error: null };
  }
  static getDerivedStateFromError(error: Error) {
    return { hasError: true, error };
  }
  componentDidCatch(error: Error, errorInfo: React.ErrorInfo) {
    console.error("[LivePanel] Error caught by boundary:", error, errorInfo);
  }
  render() {
    if (this.state.hasError) {
      return (
        <div className="rounded-md border-2 border-red-600 bg-red-950/40 p-3 text-red-300">
          <div className="font-semibold">LIVE Panel Error</div>
          <pre className="text-xs mt-2 overflow-auto">{this.state.error?.message || "Unknown error"}</pre>
          <pre className="text-xs mt-2 overflow-auto">{this.state.error?.stack || ""}</pre>
        </div>
      );
    }
    return this.props.children;
  }
}

type AnyBot = {
  symbol: string;
  is_running?: boolean;
  armed?: boolean | number;
  relay_only?: boolean | number;
  trade_mode?: string;
  position_size_usd?: number;
  position_size_pct?: number;
  expired_after_minutes?: number;
  slot_release_minutes?: number;
  position_loss_pct?: number;
  total_loss_pct?: number;
};

/**
 * Поле «число + set» для карточного вида на телефоне.
 * inputMode="decimal" открывает на iOS цифровую клавиатуру с точкой.
 */
function NumField({
  label,
  value,
  onChange,
  onSet,
  disabled,
  title,
  suffix,
  inputMode = "decimal",
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  onSet: () => void;
  disabled: boolean;
  title?: string;
  suffix?: string;
  inputMode?: "numeric" | "decimal";
}) {
  return (
    <label className="flex min-w-0 flex-col gap-1" title={title}>
      <span className="text-[11px] leading-tight text-zinc-500">{label}</span>
      <div className="flex items-center gap-1">
        <input
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") onSet();
          }}
          inputMode={inputMode}
          className="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1 font-mono text-xs"
        />
        {suffix && <span className="text-xs text-zinc-500">{suffix}</span>}
        <button
          onClick={onSet}
          disabled={disabled}
          className="shrink-0 rounded border border-zinc-700 px-2 py-1 text-xs hover:bg-zinc-800 disabled:opacity-50"
        >
          set
        </button>
      </div>
    </label>
  );
}

export default function LivePanel({ bots, onChanged }: { bots: AnyBot[]; onChanged: () => void }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [sizes, setSizes] = useState<Record<string, string>>({});
  const [pcts, setPcts] = useState<Record<string, string>>({});
  const [expiredMins, setExpiredMins] = useState<Record<string, string>>({});
  const [slotRelease, setSlotRelease] = useState<Record<string, string>>({});
  const [chainModes, setChainModes] = useState<Record<string, string>>({});
  const [loss, setLoss] = useState<Awaited<ReturnType<typeof fetchDailyLoss>> | null>(null);
  const [dd, setDd] = useState<{ drawdown_pct: number; threshold_pct: number; equity: number; reference: number; enabled: boolean } | null>(null);
  const [relay, setRelay] = useState<{ pending: number; consumed: number; skipped: number; last: any | null } | null>(null);
  const [tradingStatus, setTradingStatus] = useState<{ max_positions: number; max_positions_with_expired: number; max_position_loss_pct: number } | null>(null);
  const [globalMaxPos, setGlobalMaxPos] = useState("");
  const [globalMaxPosWithExpired, setGlobalMaxPosWithExpired] = useState("");
  const [globalPositionLossPct, setGlobalPositionLossPct] = useState("");
  const [applyingGlobalLimits, setApplyingGlobalLimits] = useState(false);
  const [savedMsg, setSavedMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [statusSyncedAt, setStatusSyncedAt] = useState<Date | null>(null);
  // Признак «пользователь изменил поле относительно серверного значения» — по
  // каждому полю отдельно. Раньше был один общий editedRef, который включался
  // при любом вводе и снимался только успешным Apply: после одной правки (даже
  // без сохранения) фоновый опрос переставал обновлять ВСЕ три поля, и в LIVE
  // казалось, что параметры «не обновляются».
  const dirtyRef = useRef({ maxPos: false, maxPosWithExpired: false, lossPct: false });

  const loadLoss = async () => {
    try { setLoss(await fetchDailyLoss()); } catch { /* ignore */ }
  };
  const loadDd = async () => {
    try { setDd(await fetchDrawdown()); } catch { /* ignore */ }
  };
  const loadRelay = async () => {
    try { setRelay(await fetchRelayStats()); } catch { /* ignore */ }
  };
  const loadTradingStatus = async () => {
    try {
      const status = await fetchTradingStatus();
      setTradingStatus(status);
      // Обновляем только те поля, которые пользователь не тронул (или вернул
      // к серверному значению), чтобы не затирать незасохранённый ввод.
      if (!dirtyRef.current.maxPos) setGlobalMaxPos(String(status.max_positions ?? 3));
      if (!dirtyRef.current.maxPosWithExpired) {
        setGlobalMaxPosWithExpired(String(status.max_positions_with_expired ?? 10));
      }
      if (!dirtyRef.current.lossPct) {
        setGlobalPositionLossPct(String(status.max_position_loss_pct ?? 5));
      }
      setStatusError(null);
      setStatusSyncedAt(new Date());
    } catch (e) {
      // Раньше ошибка глушилась, и «параметры не обновляются» выглядело как
      // залипший UI без причины. Теперь она видна рядом с Apply.
      setStatusError(String(e));
    }
  };

  /** Помечает поле «грязным», только пока в нём число, отличное от серверного. */
  const markDirty = (
    field: keyof typeof dirtyRef.current,
    value: string,
    serverValue: number | undefined,
  ) => {
    const clean = value.trim();
    dirtyRef.current[field] = clean !== "" && clean !== String(serverValue ?? "");
    setSavedMsg(null);
  };
  useEffect(() => {
    loadLoss();
    loadDd();
    loadRelay();
    loadTradingStatus();
    const id = setInterval(() => { loadLoss(); loadDd(); loadRelay(); loadTradingStatus(); }, 15000);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const run = async (key: string, fn: () => Promise<unknown>, afterSuccess?: () => void) => {
    setBusy(key); setError(null);
    try { await fn(); afterSuccess?.(); onChanged(); } catch (e) { setError(String(e)); } finally { setBusy(null); }
  };

  /**
   * Убирает локальный черновик поля, чтобы после успешного сохранения (в т.ч.
   * массового изменения из верхней панели) ввод показывал серверное значение,
   * а не устаревшую локальную копию.
   */
  const clearDraft = (
    setter: Dispatch<SetStateAction<Record<string, string>>>,
    symbol: string,
  ) => setter((prev) => {
    if (!(symbol in prev)) return prev;
    const next = { ...prev };
    delete next[symbol];
    return next;
  });

  const applyGlobalLimits = async () => {
    const maxPos = Number(globalMaxPos);
    const maxPosWithExpired = Number(globalMaxPosWithExpired);
    const positionLoss = Number(globalPositionLossPct);
    if (!Number.isFinite(maxPos) || maxPos < 0 || maxPos > 50) {
      setError("Max поз.: 0–50"); return;
    }
    if (!Number.isFinite(maxPosWithExpired) || maxPosWithExpired < 0 || maxPosWithExpired > 50) {
      setError("Max поз. + протух.: 0–50"); return;
    }
    if (!Number.isFinite(positionLoss) || positionLoss < 0 || positionLoss > 100) {
      setError("Max убыток по позиции: 0–100 %"); return;
    }
    setApplyingGlobalLimits(true); setError(null); setSavedMsg(null);
    try {
      const res = await updateGlobalLimits(maxPos, maxPosWithExpired, positionLoss);
      const saved = {
        max_positions: res?.max_positions ?? maxPos,
        max_positions_with_expired: res?.max_positions_with_expired ?? maxPosWithExpired,
        max_position_loss_pct: res?.max_position_loss_pct ?? positionLoss,
      };
      setTradingStatus(saved);
      setGlobalMaxPos(String(saved.max_positions));
      setGlobalMaxPosWithExpired(String(saved.max_positions_with_expired));
      setGlobalPositionLossPct(String(saved.max_position_loss_pct));
      dirtyRef.current = { maxPos: false, maxPosWithExpired: false, lossPct: false };
      setSavedMsg(
        `Сохранено: ${saved.max_positions} / ${saved.max_positions_with_expired} / ` +
        `убыток позиции ${saved.max_position_loss_pct}%`,
      );
      // Перечитываем /status: показываем то, что реально применилось.
      await loadTradingStatus();
    } catch (e) {
      setError(String(e));
    } finally {
      setApplyingGlobalLimits(false);
    }
  };

  const sorted = [...bots].sort((a, b) => a.symbol.localeCompare(b.symbol));

  return (
    <LivePanelErrorBoundary>
    <div className="space-y-4">
      <div className="rounded-md border-2 border-red-600 bg-red-950/40 p-3 text-red-300">
        <div className="font-semibold">LIVE — реальные деньги</div>
        <div className="text-xs mt-1">
          Боты по умолчанию не армированы: сначала Start, затем Arm. Объём: маржа в USD,
          позиция = маржа × плечо; либо маржа = % от СВОБОДНОГО депозита (availableBalance)
          — по умолчанию 1%. Приоритет: явный margin_usd важнее процента. Массово для всех —
          поле «Маржа, % · всем» в шапке страницы (здесь остаётся персональная настройка
          каждого бота). Дневной лимит:{" "}
          {loss ? `${loss.net.toFixed(2)} / -${loss.limit}` : "—"}
          {loss?.baseline ? ` (база дня $${loss.baseline.toFixed(2)}${loss.day ? `, ${loss.day}` : ""})` : ""}
          {loss?.remaining_usd !== undefined ? `, осталось $${loss.remaining_usd.toFixed(2)}` : ""}
          {loss?.tripped ? " — ЛИМИТ СРАБОТАЛ (боты остановлены)" : ""}
          {loss?.degraded ? " · ВНИМАНИЕ: биржа не ответила, плавающий PnL не учтён" : ""}
          <br />
          Просадка депозита (справочно):{" "}
          {dd ? `${dd.drawdown_pct.toFixed(1)}% / ${dd.threshold_pct}% (equity $${dd.equity.toFixed(2)}, ref $${dd.reference.toFixed(2)})` : "—"}
          {dd ? " — не закрывает позиции: закрытие делает бот по «Max убыток по позиции»" : ""}
        </div>
      </div>

      <div className="rounded-md border border-zinc-800 bg-zinc-900 p-3 text-xs">
        <div className="font-semibold text-zinc-300">Relay (testnet → live)</div>
        <div className="mt-1 text-zinc-400">
          pending={relay?.pending ?? "—"} · consumed={relay?.consumed ?? "—"} · skipped={relay?.skipped ?? "—"}
        </div>
        <div className="mt-1 text-zinc-400">
          last:{" "}
          {relay?.last
            ? `${relay.last.symbol} ${relay.last.direction} ${relay.last.preset ?? ""} @ ${String(relay.last.created_at).slice(11, 19)} (${relay.last.status ?? "pending"})`
            : "—"}
        </div>
      </div>

      <div className="rounded-md border border-zinc-800 bg-zinc-900 p-3 text-xs">
        <div className="font-semibold text-zinc-300">Глобальные лимиты позиций (все боты)</div>
        <div className="flex flex-wrap gap-4 mt-2 text-zinc-400">
          <div className="flex w-full flex-wrap items-center gap-1.5 sm:w-auto">
            <span className="text-zinc-500">Max поз.: </span>
            <span className="font-mono font-semibold text-zinc-100">{tradingStatus?.max_positions ?? "—"}</span>
            <input
              type="number"
              step="1"
              min="0"
              max="50"
              value={globalMaxPos}
              onChange={e => { markDirty("maxPos", e.target.value, tradingStatus?.max_positions); setGlobalMaxPos(e.target.value); }}
              onKeyDown={e => { if (e.key === "Enter") void applyGlobalLimits(); }}
              className="w-14 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-1 font-mono text-xs sm:py-0.5"
              title="Новое значение"
            />
          </div>
          <div className="flex w-full flex-wrap items-center gap-1.5 sm:w-auto">
            <span className="text-zinc-500">Max поз. + протух.: </span>
            <span className="font-mono font-semibold text-zinc-100">{tradingStatus?.max_positions_with_expired ?? "—"}</span>
            <input
              type="number"
              step="1"
              min="0"
              max="50"
              value={globalMaxPosWithExpired}
              onChange={e => { markDirty("maxPosWithExpired", e.target.value, tradingStatus?.max_positions_with_expired); setGlobalMaxPosWithExpired(e.target.value); }}
              onKeyDown={e => { if (e.key === "Enter") void applyGlobalLimits(); }}
              className="w-14 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-1 font-mono text-xs sm:py-0.5"
              title="Новое значение"
            />
          </div>
          <div className="flex w-full flex-wrap items-center gap-1.5 sm:w-auto">
            <span className="text-zinc-500">Max убыток по позиции, %: </span>
            <span className="font-mono font-semibold text-zinc-100">{tradingStatus?.max_position_loss_pct ?? "—"}</span>
            <input
              type="number"
              step="1"
              min="0"
              max="100"
              value={globalPositionLossPct}
              onChange={e => { markDirty("lossPct", e.target.value, tradingStatus?.max_position_loss_pct); setGlobalPositionLossPct(e.target.value); }}
              onKeyDown={e => { if (e.key === "Enter") void applyGlobalLimits(); }}
              className="w-14 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-1 font-mono text-xs sm:py-0.5"
              title="Убыток всей позиции (сумма всех ног цикла) в % от депозита: при достижении — принудительное закрытие. 0 = выкл."
            />
          </div>
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            onClick={applyGlobalLimits}
            disabled={applyingGlobalLimits || busy !== null}
            className="border-zinc-700 text-zinc-200 hover:bg-zinc-800"
          >
            {applyingGlobalLimits ? "Working..." : "Apply"}
          </Button>
          <span className="text-zinc-500">(пишет все три значения сразу)</span>
          {savedMsg && <span className="text-xs text-green-400">{savedMsg}</span>}
          {statusError && (
            <span className="text-xs text-amber-400" title={statusError}>
              параметры с сервера не обновились: {statusError}
            </span>
          )}
          {!statusError && statusSyncedAt && (
            <span className="text-xs text-zinc-500">синхр. {fmtKyivTime(statusSyncedAt.toISOString())}</span>
          )}
          {error && <span className="text-xs text-red-400">{error}</span>}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <button
          className="w-full rounded-md bg-red-700 px-3 py-2 text-sm text-white hover:bg-red-600 disabled:opacity-50 sm:w-auto sm:py-1.5"
          disabled={busy !== null}
          onClick={() => {
            if (confirm("Закрыть ВСЕ позиции по рынку и остановить всех live-ботов?")) {
              void run("close-all", () => closeAllLive());
            }
          }}
        >
          Close all &amp; Stop (kill-switch)
        </button>
        {error && <span className="text-xs text-red-400">{error}</span>}
      </div>

      {/* Телефон/планшет: по карточке на бота, без горизонтальной прокрутки */}
      <div className="space-y-3 lg:hidden">
        {sorted.map((b) => {
          const armed = Boolean(Number(b.armed ?? 0));
          const relayOnly = Boolean(Number(b.relay_only ?? 0));
          const sizeVal = sizes[b.symbol] ?? String(b.position_size_usd ?? 0);
          const pctVal = pcts[b.symbol] ?? String(b.position_size_pct ?? 1);
          const expVal = expiredMins[b.symbol] ?? String(b.expired_after_minutes ?? 120);
          const slotVal = slotRelease[b.symbol] ?? String(b.slot_release_minutes ?? 360);
          return (
            <div key={b.symbol} className="rounded-lg border border-zinc-800 bg-zinc-900 p-3">
              <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="font-mono text-base font-semibold text-zinc-100">{b.symbol}</span>
                  <span
                    className={`rounded px-1.5 py-0.5 text-[11px] ${
                      b.is_running ? "bg-green-900/50 text-green-300" : "bg-zinc-800 text-zinc-400"
                    }`}
                  >
                    {b.is_running ? "RUNNING" : "STOPPED"}
                  </span>
                  {armed && (
                    <span className="rounded bg-red-900/60 px-1.5 py-0.5 font-mono text-[11px] text-red-300">
                      ARMED
                    </span>
                  )}
                  {String(b.chain_mode ?? "off") === "fee_addon_x2" && (
                    <span className="rounded bg-yellow-900/40 px-1.5 py-0.5 font-mono text-[11px] text-yellow-300 border border-yellow-500/30">
                      2x
                    </span>
                  )}
                </div>
                {armed ? (
                  <button
                    className="shrink-0 rounded border border-zinc-700 px-3 py-1.5 text-xs hover:bg-zinc-800 disabled:opacity-50"
                    disabled={busy !== null}
                    onClick={() => void run(`disarm-${b.symbol}`, () => disarmBot(b.symbol))}
                  >
                    Disarm
                  </button>
                ) : (
                  <button
                    className="shrink-0 rounded border border-red-600 px-3 py-1.5 text-xs text-red-300 hover:bg-red-900/40 disabled:opacity-50"
                    disabled={busy !== null}
                    onClick={() => void run(`arm-${b.symbol}`, () => armBot(b.symbol))}
                  >
                    Arm
                  </button>
                )}
              </div>

              <div className="mt-2 flex flex-wrap items-center gap-2">
                <button
                  className={`rounded border px-2 py-1 text-xs ${
                    relayOnly
                      ? "border-red-600 text-red-300 hover:bg-red-900/40"
                      : "border-zinc-700 text-zinc-400 hover:bg-zinc-800"
                  }`}
                  disabled={busy !== null}
                  onClick={() => void run(`relay-${b.symbol}`, () => setRelayOnly(b.symbol, !relayOnly))}
                  title="relay-only: бот торгует только сигналы, переданные из testnet"
                >
                  {relayOnly ? "relay-only" : "own"}
                </button>
                <select
                  value={b.trade_mode ?? "manual"}
                  onChange={(e) =>
                    void run(`mode-${b.symbol}`, () => updateConfig(b.symbol, { trade_mode: e.target.value }))
                  }
                  className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
                  title="manual — входы только вручную/по relay, auto — по сигналам стратегии"
                >
                  <option value="manual">manual</option>
                  <option value="auto">auto</option>
                </select>
                <select
                  value={chainModes[b.symbol] ?? String(b.chain_mode ?? "off")}
                  onChange={(e) =>
                    void run(`chain-${b.symbol}`, () =>
                      updateConfig(b.symbol, { chain_mode: e.target.value }),
                    )
                  }
                  className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
                  title="chain_mode: off — обычная логика; fee_addon_x2 — удвоение позиции на каждом шаге реверс-цепочки (без конфиг-капа на нотионал)"
                >
                  <option value="off">off</option>
                  <option value="fee_addon_x2">fee_addon_x2 (2×)</option>
                </select>
              </div>

              <div className="mt-3 grid grid-cols-2 gap-2">
                <NumField
                  label="Маржа, $"
                  value={sizeVal}
                  onChange={(v) => setSizes((s) => ({ ...s, [b.symbol]: v }))}
                  onSet={() => void run(`size-${b.symbol}`, () => updateConfig(b.symbol, { position_size_usd: Number(sizeVal) || 0 }), () => clearDraft(setSizes, b.symbol))}
                  disabled={busy !== null}
                  title="Маржа в USD на одну новую позицию. Позиция = маржа × плечо. 0 = использовать % от свободного депозита."
                />
                <NumField
                  label="Маржа от своб. депозита, %"
                  suffix="%"
                  value={pctVal}
                  onChange={(v) => setPcts((s) => ({ ...s, [b.symbol]: v }))}
                  onSet={() => void run(`pct-${b.symbol}`, () => updateConfig(b.symbol, { position_size_pct: Number(pctVal) || 0 }), () => clearDraft(setPcts, b.symbol))}
                  disabled={busy !== null}
                  title="Маржа как % от свободного депозита. Явная маржа в USD важнее процента."
                />
                <NumField
                  label="Протухание, мин"
                  inputMode="numeric"
                  value={expVal}
                  onChange={(v) => setExpiredMins((s) => ({ ...s, [b.symbol]: v }))}
                  onSet={() => void run(`exp-${b.symbol}`, () => updateConfig(b.symbol, { expired_after_minutes: Number(expVal) || 0 }))}
                  disabled={busy !== null}
                  title="Позиция старше N минут считается протухшей (перестаёт занимать слот max_positions). 0 = выкл."
                />
                <NumField
                  label="Слот, мин"
                  inputMode="numeric"
                  value={slotVal}
                  onChange={(v) => setSlotRelease((s) => ({ ...s, [b.symbol]: v }))}
                  onSet={() => void run(`slot-${b.symbol}`, () => updateConfig(b.symbol, { slot_release_minutes: Number(slotVal) || 0 }))}
                  disabled={busy !== null}
                  title="Через сколько минут позиция перестаёт занимать слот max_positions. 0 = никогда. Позиция при этом НЕ закрывается."
                />
              </div>
            </div>
          );
        })}
      </div>

      <div className="hidden overflow-x-auto rounded-md border border-zinc-800 lg:block">
        <table className="min-w-[1100px] text-xs">
          <thead>
            <tr className="text-left text-zinc-500">
              <th className="sticky left-0 z-10 bg-red-950 pr-3 pl-2">symbol</th>
              <th className="pr-3">running</th>
              <th className="pr-3">armed</th>
              <th className="pr-3">relay-only</th>
              <th className="pr-3">trade_mode</th>
              <th className="pr-3" title="chain_mode: fee_addon_x2 — удвоение позиции на каждом шаге реверс-цепочки">2x</th>
              <th className="pr-3">margin_usd (позиция = ×плечо)</th>
              <th className="pr-3">free % (маржа от своб. депозита)</th>
              <th className="pr-3">протухание, мин</th>
              <th className="pr-3" title="Через сколько минут позиция перестаёт занимать слот max_positions (не закрывается)">слот, мин</th>
              <th className="pr-3">actions</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((b) => {
              const armed = Boolean(Number(b.armed ?? 0));
              const sizeVal = sizes[b.symbol] ?? String(b.position_size_usd ?? 0);
              const pctVal = pcts[b.symbol] ?? String(b.position_size_pct ?? 1);
              return (
                <tr key={b.symbol} className="border-t border-zinc-800">
                  <td className="sticky left-0 z-10 bg-red-950 pr-3 pl-2 font-mono">{b.symbol}</td>
                  <td className="pr-3">{b.is_running ? "yes" : "—"}</td>
                  <td className={`pr-3 font-mono ${armed ? "text-red-400" : "text-zinc-500"}`}>
                    {armed ? "ARMED" : "—"}
                  </td>
                  <td className="pr-3">
                    {(() => {
                      const ro = Boolean(Number(b.relay_only ?? 0));
                      return (
                        <button
                          className={`rounded border px-2 py-1 sm:py-0.5 ${ro ? "border-red-600 text-red-300 hover:bg-red-900/40" : "border-zinc-700 text-zinc-400 hover:bg-zinc-800"}`}
                          disabled={busy !== null}
                          onClick={() => void run(`relay-${b.symbol}`, () => setRelayOnly(b.symbol, !ro))}
                        >
                          {ro ? "relay-only" : "own"}
                        </button>
                      );
                    })()}
                  </td>
                  <td className="pr-3">
                    <select
                      value={b.trade_mode ?? "manual"}
                      onChange={(e) =>
                        void run(`mode-${b.symbol}`, () => updateConfig(b.symbol, { trade_mode: e.target.value }))
                      }
                      className="rounded border border-zinc-700 bg-zinc-900 px-1 py-1 sm:py-0.5"
                    >
                      <option value="manual">manual</option>
                      <option value="auto">auto</option>
                    </select>
                  </td>
                  <td className="pr-3">
                    {(() => {
                      const cm = String(b.chain_mode ?? "off");
                      const isX2 = cm === "fee_addon_x2";
                      return (
                        <button
                          className={`rounded border px-2 py-1 sm:py-0.5 font-mono text-[11px] ${isX2 ? "border-yellow-500 bg-yellow-900/30 text-yellow-300" : "border-zinc-700 text-zinc-500 hover:bg-zinc-800"}`}
                          disabled={busy !== null}
                          onClick={() =>
                            void run(`chain-${b.symbol}`, () =>
                              updateConfig(b.symbol, {
                                chain_mode: isX2 ? "off" : "fee_addon_x2",
                              }),
                            )
                          }
                          title={`chain_mode: ${cm} (${isX2 ? "вкл: удвоение позиции на шаге реверса" : "выкл"})`}
                        >
                          {isX2 ? "2x" : "—"}
                        </button>
                      );
                    })()}
                  </td>
                  <td className="pr-3">
                    <input
                      value={sizeVal}
                      onChange={(e) => setSizes((s) => ({ ...s, [b.symbol]: e.target.value }))}
                      className="w-24 rounded border border-zinc-700 bg-zinc-900 px-1 py-1 font-mono sm:py-0.5"
                    />
                    <button
                      className="ml-1 rounded border border-zinc-700 px-1.5 py-1 hover:bg-zinc-800 sm:py-0.5 disabled:opacity-50"
                      disabled={busy !== null}
                      onClick={() =>
                        void run(`size-${b.symbol}`, () =>
                          updateConfig(b.symbol, { position_size_usd: Number(sizeVal) || 0 }),
                          () => clearDraft(setSizes, b.symbol),
                        )
                      }
                    >
                      set
                    </button>
                  </td>
                  <td className="pr-3">
                    <input
                      value={pctVal}
                      onChange={(e) => setPcts((s) => ({ ...s, [b.symbol]: e.target.value }))}
                      className="w-16 rounded border border-zinc-700 bg-zinc-900 px-1 py-1 font-mono sm:py-0.5"
                    />
                    <span className="ml-0.5 text-zinc-500">%</span>
                    <button
                      className="ml-1 rounded border border-zinc-700 px-1.5 py-1 hover:bg-zinc-800 sm:py-0.5 disabled:opacity-50"
                      disabled={busy !== null}
                      onClick={() =>
                        void run(`pct-${b.symbol}`, () =>
                          updateConfig(b.symbol, { position_size_pct: Number(pctVal) || 0 }),
                          () => clearDraft(setPcts, b.symbol),
                        )
                      }
                    >
                      set
                    </button>
                  </td>
                  <td className="pr-3">
                    <input
                      value={expiredMins[b.symbol] ?? String(b.expired_after_minutes ?? 120)}
                      onChange={(e) => setExpiredMins((s) => ({ ...s, [b.symbol]: e.target.value }))}
                      className="w-16 rounded border border-zinc-700 bg-zinc-900 px-1 py-1 font-mono sm:py-0.5"
                    />
                    <button
                      className="ml-1 rounded border border-zinc-700 px-1.5 py-1 hover:bg-zinc-800 sm:py-0.5 disabled:opacity-50"
                      disabled={busy !== null}
                      onClick={() =>
                        void run(`exp-${b.symbol}`, () =>
                          updateConfig(b.symbol, { expired_after_minutes: Number(expiredMins[b.symbol]) || 0 }),
                        )
                      }
                    >
                      set
                    </button>
                  </td>
                  <td className="pr-3">
                    <input
                      value={slotRelease[b.symbol] ?? String(b.slot_release_minutes ?? 360)}
                      onChange={(e) => setSlotRelease((s) => ({ ...s, [b.symbol]: e.target.value }))}
                      className="w-16 rounded border border-zinc-700 bg-zinc-900 px-1 py-1 font-mono sm:py-0.5"
                    />
                    <button
                      className="ml-1 rounded border border-zinc-700 px-1.5 py-1 hover:bg-zinc-800 sm:py-0.5 disabled:opacity-50"
                      disabled={busy !== null}
                      onClick={() =>
                        void run(`slot-${b.symbol}`, () =>
                          updateConfig(b.symbol, { slot_release_minutes: Number(slotRelease[b.symbol]) || 0 }),
                        )
                      }
                    >
                      set
                    </button>
                  </td>
                  <td className="pr-3">
                    {armed ? (
                      <button
                        className="rounded border border-zinc-700 px-2 py-1 sm:py-0.5 hover:bg-zinc-800 disabled:opacity-50"
                        disabled={busy !== null}
                        onClick={() => void run(`disarm-${b.symbol}`, () => disarmBot(b.symbol))}
                      >
                        Disarm
                      </button>
                    ) : (
                      <button
                        className="rounded border border-red-600 px-2 py-1 sm:py-0.5 text-red-300 hover:bg-red-900/40 disabled:opacity-50"
                        disabled={busy !== null}
                        onClick={() => void run(`arm-${b.symbol}`, () => armBot(b.symbol))}
                      >
                        Arm
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
    </LivePanelErrorBoundary>
  );
}
