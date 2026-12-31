import { useEffect, useRef, useState, Component, ReactNode, type Dispatch, type SetStateAction } from "react";
import { RefreshCw } from "lucide-react";
import {
  armBot,
  disarmBot,
  closeAllLive,
  fetchDailyLoss,
  fetchDrawdown,
  fetchRelayStats,
  setRelayOnly,
  updateConfig,
  fetchTradingStatus,
  updateGlobalLimits,
  fetchGlobalMaxChainLegs,
  updateGlobalMaxChainLegs,
  scalePreview,
  scaleExecute,
  scaleReducePreview,
  scaleReduceExecute,
} from "./hooks/useApi";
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
  max_chain_legs?: number;
  position?: {
    direction: string;
    entry_price: number;
    total_qty: number;
    remaining_qty: number;
    sl_price?: number;
    tp1_price?: number;
    tp2_price?: number;
    tp1_hit?: boolean;
  } | null;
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

function fmtPrice(n: number | null | undefined) {
  if (n == null || !Number.isFinite(n)) return "0";
  const abs = Math.abs(n);
  if (abs >= 1000) return n.toFixed(2);
  if (abs >= 1) return n.toFixed(4);
  if (abs >= 0.01) return n.toFixed(5);
  return n.toPrecision(6);
}

/**
 * Модалка изменения объёма позиции (добавка / убавление), дублирует логику из
 * вкладки сделок (Dashboard.tsx → ScaleVolumeModal). Открывается по кнопке
 * «Объём» на карточке бота и в строке десктоп-таблицы LivePanel.
 */
function ScaleVolumeModal({
  bot,
  onClose,
}: {
  bot: AnyBot;
  onClose: () => void;
}) {
  const [amount, setAmount] = useState("");
  const [mode, setMode] = useState<"add" | "reduce">("add");
  const [preview, setPreview] = useState<{ ok: boolean; error?: string; plan?: any; before?: any; after?: any; warnings?: string[] } | null>(null);
  const [done, setDone] = useState<{ ok: boolean; after?: any; warnings?: string[] } | null>(null);
  const [busy, setBusy] = useState<"preview" | "execute" | null>(null);
  const [error, setError] = useState<string | null>(null);

  const pos = bot.position;
  const amountNum = Number(amount);
  const amountValid = Number.isFinite(amountNum) && amountNum > 0;
  const isReduce = mode === "reduce";
  const symbol = bot.symbol;
  // Команду объёма исполняет процесс бота через data/scale_cmd. Если бот
  // остановлен, отвечать некому и сервис висит до таймаута (30 с) — на фронте
  // отказываем сразу, чтобы не показывать «бот не ответил».
  const botStopped = bot.is_running === false;
  const stoppedMsg = "Бот остановлен — команду объёма некому исполнить. Запустите бота и повторите.";

  const resetCalc = () => { setPreview(null); setDone(null); setError(null); };

  async function handlePreview() {
    if (botStopped) { setError(stoppedMsg); return; }
    if (!amountValid) { setError("Введите сумму больше 0"); return; }
    setBusy("preview"); setError(null); setPreview(null); setDone(null);
    try {
      const r = isReduce
        ? await scaleReducePreview(symbol, amountNum)
        : await scalePreview(symbol, amountNum);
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
        ? await scaleReduceExecute(symbol, amountNum)
        : await scaleExecute(symbol, amountNum);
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

  const usd = (v?: number | null) =>
    v == null ? "—" : `${v < 0 ? "−" : ""}$${Math.abs(v).toFixed(2)}`;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" onClick={onClose}>
      <div
        className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-xl border border-zinc-700 bg-zinc-900 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-4">
          <div>
            <h3 className="text-base font-semibold text-zinc-100">
              {isReduce ? "Уменьшить объём" : "Добавить объём"} · {symbol}
            </h3>
            <p className="text-xs text-zinc-500">
              {pos?.direction} · текущий вход ${fmtPrice(pos?.entry_price ?? 0)} · объём {pos?.remaining_qty ?? "—"}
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

          {plan && before && (
            <div className="rounded border border-zinc-700 bg-zinc-950/40 p-3">
              <table className="w-full text-xs text-zinc-300">
                <tbody>
                  <tr>
                    <td className="pr-4">Средний вход</td>
                    <td className="text-right">${fmtPrice(before.entry)}</td>
                    <td className="text-right">${fmtPrice(plan.new_entry)}</td>
                  </tr>
                  <tr>
                    <td className="pr-4">Объём</td>
                    <td className="text-right">${before.qty ?? "—"}</td>
                    <td className="text-right">${plan.new_qty ?? "—"}</td>
                  </tr>
                  <tr>
                    <td className="pr-4">Убыток по позиции при SL, $</td>
                    <td className="text-right">{usd(before.position_loss_usd)}</td>
                    <td className="text-right">{usd(plan.new_position_loss_usd)}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          )}

          {preview && !plan && busy === null && (
            <div className="text-[11px] text-zinc-500">Нажмите «Пересчитать», чтобы увидеть план.</div>
          )}

          {error && (
            <div className="text-[11px] text-red-400">{error}</div>
          )}

          {busy === "execute" && (
            <div className="text-[11px] text-zinc-500">Выполняется…</div>
          )}

          {done && (
            <div className="rounded border border-emerald-500/40 bg-emerald-500/10 p-3">
              <p className="text-xs text-emerald-300">
                {isReduce
                  ? `Объём уменьшен до ${after?.qty ?? "—"}, вход ${fmtPrice(after?.entry)}, SL ${fmtPrice(after?.sl)}, TP ${fmtPrice(after?.tp)}.`
                  : `Объём ${after?.qty ?? "—"}, вход ${fmtPrice(after?.entry)}, SL ${fmtPrice(after?.sl)}, TP ${fmtPrice(after?.tp)}.`}
              </p>
              {warnings.length > 0 && (
                <ul className="text-xs text-yellow-300 mt-1 list-disc list-inside space-y-0.5">
                  {warnings.map((w, i) => <li key={i}>{w}</li>)}
                </ul>
              )}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-3">
            <Button variant="outline" size="sm" onClick={onClose} disabled={busy !== null}>
              Закрыть
            </Button>
            {plan && preview && amountValid && busy === null && (
              <Button size="sm" onClick={handleExecute} disabled={busy !== null}>
                {busy === "execute" ? <RefreshCw className="w-4 h-4 mr-1.5 animate-spin" /> : <RefreshCw className="w-4 h-4 mr-1.5" />}
                Выполнить
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

export default function LivePanel({ bots, onChanged }: { bots: AnyBot[]; onChanged: () => void }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [scaleTrade, setScaleTrade] = useState<AnyBot | null>(null);
  const [sizes, setSizes] = useState<Record<string, string>>({});
  const [pcts, setPcts] = useState<Record<string, string>>({});
  const [expiredMins, setExpiredMins] = useState<Record<string, string>>({});
  const [slotRelease, setSlotRelease] = useState<Record<string, string>>({});
  const [chainModes, setChainModes] = useState<Record<string, string>>({});
  const [maxChainLegs, setMaxChainLegs] = useState<Record<string, string>>({});
  const [tradeModes, setTradeModes] = useState<Record<string, string>>({});
  const [loss, setLoss] = useState<Awaited<ReturnType<typeof fetchDailyLoss>> | null>(null);
  const [dd, setDd] = useState<{ drawdown_pct: number; threshold_pct: number; equity: number; reference: number; enabled: boolean } | null>(null);
  const [relay, setRelay] = useState<{ pending: number; consumed: number; skipped: number; last: any | null } | null>(null);
  const [tradingStatus, setTradingStatus] = useState<{ max_positions: number; max_positions_with_expired: number; max_position_loss_pct: number } | null>(null);
  const [globalMaxPos, setGlobalMaxPos] = useState("");
  const [globalMaxPosWithExpired, setGlobalMaxPosWithExpired] = useState("");
  const [globalPositionLossPct, setGlobalPositionLossPct] = useState("");
  const [globalMaxChainLegs, setGlobalMaxChainLegs] = useState("");
  const globalMaxChainLegsDirtyRef = useRef(false);
  const [applyingGlobalMaxChainLegs, setApplyingGlobalMaxChainLegs] = useState(false);
  const [applyingGlobalLimits, setApplyingGlobalLimits] = useState(false);
  const [expiredAll, setExpiredAll] = useState("");
  const [applyingExpiredAll, setApplyingExpiredAll] = useState(false);
  const [expiredMsg, setExpiredMsg] = useState<{ text: string; ok: boolean } | null>(null);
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
  const loadGlobalMaxChainLegs = async () => {
    // Не затираем выбор пользователя фоновым опросом, пока он не нажал Set all.
    if (globalMaxChainLegsDirtyRef.current) return;
    try {
      const data = await fetchGlobalMaxChainLegs();
      const val = data?.max_chain_legs ?? null;
      setGlobalMaxChainLegs(val == null ? "" : String(val));
    } catch (e) {
      setError(String(e));
    }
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
    loadGlobalMaxChainLegs();
    const id = setInterval(() => { loadLoss(); loadDd(); loadRelay(); loadTradingStatus(); loadGlobalMaxChainLegs(); }, 15000);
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

  /**
   * Сохраняет сразу все редактируемые поля бота с LIVE-вкладки: trade_mode,
   * chain_mode, маржу ($ и %), протухание и слот. Раньше каждый селект
   * сохранялся мгновенно, а кнопки Save не было — теперь у оператора один
   * явный «Save» на бота (и на карточке, и в строке таблицы).
   */
  const saveBot = (b: AnyBot) => {
    const payload: Record<string, unknown> = {
      trade_mode: tradeModes[b.symbol] ?? b.trade_mode ?? "manual",
      chain_mode: chainModes[b.symbol] ?? String(b.chain_mode ?? "off"),
      max_chain_legs: Number(maxChainLegs[b.symbol] ?? b.max_chain_legs ?? 4) || 0,
      position_size_usd: Number(sizes[b.symbol] ?? b.position_size_usd ?? 0) || 0,
      position_size_pct: Number(pcts[b.symbol] ?? b.position_size_pct ?? 1) || 0,
      expired_after_minutes: Number(expiredMins[b.symbol] ?? b.expired_after_minutes ?? 120) || 0,
      slot_release_minutes: Number(slotRelease[b.symbol] ?? b.slot_release_minutes ?? 360) || 0,
    };
    void run(`save-${b.symbol}`, () => updateConfig(b.symbol, payload), () => {
      clearDraft(setSizes, b.symbol);
      clearDraft(setPcts, b.symbol);
      clearDraft(setExpiredMins, b.symbol);
      clearDraft(setSlotRelease, b.symbol);
      clearDraft(setTradeModes, b.symbol);
      clearDraft(setChainModes, b.symbol);
      clearDraft(setMaxChainLegs, b.symbol);
    });
  };

  const applyGlobalMaxChainLegs = async () => {
    const raw = globalMaxChainLegs.trim().replace(",", ".");
    let val: number | null = null;
    if (raw !== "") {
      val = Number(raw);
      if (!Number.isInteger(val) || val < 0) {
        setError("max_chain_legs: целое >= 0 (пусто = по настройкам ботов)"); return;
      }
    }
    setApplyingGlobalMaxChainLegs(true); setError(null); setSavedMsg(null);
    try {
      const data = await updateGlobalMaxChainLegs(val);
      globalMaxChainLegsDirtyRef.current = false;
      const saved = data?.max_chain_legs ?? null;
      setGlobalMaxChainLegs(saved == null ? "" : String(saved));
      setSavedMsg(
        saved == null
          ? "Глобальный лимит сброшен — у каждого бота своё значение max_chain_legs"
          : `max_chain_legs для всех ботов = ${saved} (без перезапуска, подхватится при следующем шаге цепочки)`,
      );
    } catch (e) {
      setError(String(e));
    } finally {
      setApplyingGlobalMaxChainLegs(false);
    }
  };

  const applyGlobalLimits = async () => {
    // Мобильные клавиатуры могут прислать десятичную запятую.
    const parseNum = (s: string) => Number(s.trim().replace(",", "."));
    const maxPos = parseNum(globalMaxPos);
    const maxPosWithExpired = parseNum(globalMaxPosWithExpired);
    const positionLoss = parseNum(globalPositionLossPct);
    if (!Number.isFinite(maxPos) || maxPos < 0 || maxPos > 200) {
      setError("Max поз.: 0–200"); return;
    }
    if (!Number.isFinite(maxPosWithExpired) || maxPosWithExpired < 0 || maxPosWithExpired > 200) {
      setError("Max поз. + протух.: 0–200"); return;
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

  // Общее значение протухания по всем ботам (null — значения различаются).
  // Показываем его как placeholder, чтобы не подставлять чужое число в input.
  const commonExpiredMinutes = (() => {
    if (bots.length === 0) return 120;
    const first = Number(bots[0].expired_after_minutes ?? 120);
    return bots.every(b => Number(b.expired_after_minutes ?? 120) === first) ? first : null;
  })();

  /**
   * Массовое изменение времени протухания (expired_after_minutes) для всех
   * ботов из мобильной LIVE-панели. На десктопе то же самое делается колонкой
   * «протухание, мин» в таблице, поэтому здесь блок показывается только < lg.
   */
  const applyExpiredToAll = async () => {
    // Если поле не тронули — применяем общее значение, показанное в placeholder.
    const fallback = commonExpiredMinutes === null ? "" : String(commonExpiredMinutes);
    const raw = (expiredAll.trim() || fallback).replace(",", ".");
    const minutes = Number(raw);
    if (!raw || !Number.isFinite(minutes) || minutes < 0 || minutes > 10080) {
      setExpiredMsg({ text: "Укажите 0–10080 мин (0 = выкл).", ok: false });
      return;
    }
    const targets = bots.map(b => b.symbol);
    if (targets.length === 0) {
      setExpiredMsg({ text: "Нет ботов для обновления.", ok: false });
      return;
    }
    if (!confirm(
      `Задать время протухания ${minutes} мин сразу ${targets.length} ботам?\n\n` +
      "Позиция старше этого времени перестаёт занимать слот max_positions и " +
      "закрывается рынком при минимальном плюсе.\n\n" +
      "Изменение запишется в БД и в config_*.yaml и подействует в том числе на уже открытые позиции.",
    )) return;

    setApplyingExpiredAll(true);
    setExpiredMsg(null);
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
    }
    setApplyingExpiredAll(false);
    // Сбрасываем per-bot черновики, чтобы карточки показали серверные значения.
    setExpiredMins({});
    setExpiredAll("");
    setExpiredMsg({
      text: failed.length
        ? `Готово с ошибками: ${targets.length - failed.length} из ${targets.length}. Проблемные: ${failed.join(", ")}.`
        : `Готово: протухание ${minutes} мин задано всем ${targets.length} ботам.`,
      ok: failed.length === 0,
    });
    onChanged();
  };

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
              max="200"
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
              max="200"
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
              type="text"
              inputMode="decimal"
              step="any"
              min="0"
              max="100"
              value={globalPositionLossPct}
              onChange={e => { markDirty("lossPct", e.target.value, tradingStatus?.max_position_loss_pct); setGlobalPositionLossPct(e.target.value); }}
              onKeyDown={e => { if (e.key === "Enter") void applyGlobalLimits(); }}
              className="w-14 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-1 font-mono text-xs sm:py-0.5"
              title="Убыток всей позиции (сумма всех ног цикла) в % от депозита: при достижении — принудительное закрытие. 0 = выкл."
            />
          </div>
          <div className="flex w-full flex-wrap items-center gap-1.5 sm:w-auto">
            <span className="text-zinc-500">Макс. ног реверса (все боты): </span>
            <span className="font-mono font-semibold text-zinc-100">{globalMaxChainLegs === "" ? "по ботам" : globalMaxChainLegs}</span>
            <select
              value={globalMaxChainLegs}
              onChange={e => { globalMaxChainLegsDirtyRef.current = true; setGlobalMaxChainLegs(e.target.value); }}
              onKeyDown={e => { if (e.key === "Enter") void applyGlobalMaxChainLegs(); }}
              className="w-auto min-w-14 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-1 font-mono text-xs sm:py-0.5"
              title="max_chain_legs для ВСЕХ ботов одновременно. Без перезапуска: подхватится при следующем вызове chain_max_steps(). 0 = без лимита. Пусто = у каждого бота своё значение."
            >
              <option value="">— по настройкам ботов</option>
              <option value="0">0 (без лимита)</option>
              <option value="1">1 (без реверсов)</option>
              <option value="2">2</option>
              <option value="3">3</option>
              <option value="4">4</option>
              <option value="5">5</option>
              <option value="6">6</option>
              <option value="8">8</option>
              <option value="10">10</option>
            </select>
            <Button
              size="sm"
              variant="outline"
              onClick={() => void applyGlobalMaxChainLegs()}
              disabled={applyingGlobalMaxChainLegs || busy !== null}
              className="border-zinc-700 text-zinc-200 hover:bg-zinc-800 h-7"
            >
              {applyingGlobalMaxChainLegs ? "…" : "Set all"}
            </Button>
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

      {/* Телефон/планшет: массовое протухание. На десктопе это колонка в таблице. */}
      <div className="rounded-md border border-zinc-800 bg-zinc-900 p-3 text-xs lg:hidden">
        <div className="font-semibold text-zinc-300">Протухание, мин · всем ботам</div>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <input
            type="number"
            inputMode="numeric"
            step="1"
            min="0"
            max="10080"
            placeholder={commonExpiredMinutes === null ? "разные" : String(commonExpiredMinutes)}
            value={expiredAll}
            onChange={e => { setExpiredMsg(null); setExpiredAll(e.target.value); }}
            onKeyDown={e => { if (e.key === "Enter") void applyExpiredToAll(); }}
            className="w-20 rounded border border-zinc-700 bg-zinc-900 px-1.5 py-1 font-mono text-xs"
            title="Время протухания позиции в минутах. Позиция старше этого времени перестаёт занимать слот max_positions и закрывается рынком при минимальном плюсе. 0 = выкл."
          />
          <Button
            size="sm"
            variant="outline"
            onClick={() => void applyExpiredToAll()}
            disabled={applyingExpiredAll || busy !== null}
            className="border-zinc-700 text-zinc-200 hover:bg-zinc-800"
          >
            {applyingExpiredAll ? "Working..." : "Применить всем"}
          </Button>
          <span className="text-zinc-500">0 = выкл.</span>
          {expiredMsg && (
            <span className={expiredMsg.ok ? "text-xs text-green-400" : "text-xs text-red-400"}>
              {expiredMsg.text}
            </span>
          )}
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
                    // Реальная стоимость позиции на бирже (цена × объем), не плановая настройка margins.
          const pos = b.position;
          const realPosUsd = pos && Number(pos.total_qty) > 0
            ? Number(pos.total_qty) * Number(b.current_price ?? pos.entry_price ?? 0)
            : 0;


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
                  value={tradeModes[b.symbol] ?? b.trade_mode ?? "manual"}
                  onChange={(e) => setTradeModes((s) => ({ ...s, [b.symbol]: e.target.value }))}
                  className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
                  title="manual — входы только вручную/по relay, auto — по сигналам стратегии. Применяется по кнопке Save."
                >
                  <option value="manual">manual</option>
                  <option value="auto">auto</option>
                </select>
                <select
                  value={chainModes[b.symbol] ?? String(b.chain_mode ?? "off")}
                  onChange={(e) => setChainModes((s) => ({ ...s, [b.symbol]: e.target.value }))}
                  className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
                  title="chain_mode: off — обычная логика; fee_addon_x2 — удвоение позиции на каждом шаге реверс-цепочки (без конфиг-капа на нотионал). Применяется по кнопке Save."
                >
                  <option value="off">off</option>
                  <option value="fee_addon_x2">fee_addon_x2 (2×)</option>
                </select>
                <select
                  value={maxChainLegs[b.symbol] ?? String(b.max_chain_legs ?? 4)}
                  onChange={(e) => setMaxChainLegs((s) => ({ ...s, [b.symbol]: e.target.value }))}
                  className="rounded border border-zinc-700 bg-zinc-900 px-2 py-1 text-xs"
                  title="max_chain_legs: макс. число ног в реверс-цепочке (включая исходную). 1 = без реверсов, <= 0 = без лимита. Применяется по кнопке Save."
                >
                  <option value="0">без лимита (0)</option>
                  <option value="1">1 (без реверсов)</option>
                  <option value="2">2</option>
                  <option value="3">3</option>
                  <option value="4">4 (по умолчанию)</option>
                  <option value="5">5</option>
                  <option value="6">6</option>
                  <option value="8">8</option>
                  <option value="10">10</option>
                </select>
                <Button
                  size="sm"
                  variant="outline"
                  className="border-emerald-600 text-emerald-300 hover:bg-emerald-900/30"
                  disabled={busy !== null}
                  onClick={() => saveBot(b)}
                  title="Сохранить все поля этого бота: trade_mode, chain_mode, маржу, протухание, слот"
                >
                  {busy === `save-${b.symbol}` ? "Saving..." : "Save"}
                </Button>
              </div>

              {pos && (
                <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                  <span className="text-zinc-400">Стоп (SL):</span>
                  <span className="font-mono text-red-300">{pos.sl_price != null ? fmtPrice(pos.sl_price) : "—"}</span>
                  <span className="text-zinc-400">Тейк 1:</span>
                  <span className="font-mono text-emerald-300">{pos.tp1_price != null ? fmtPrice(pos.tp1_price) : "—"}</span>
                  <span className="text-zinc-400">Тейк 2:</span>
                  <span className="font-mono text-emerald-300">{pos.tp2_price != null ? fmtPrice(pos.tp2_price) : "—"}</span>
                </div>
              )}
              <div className="mt-3 grid grid-cols-2 gap-2">
                <div className="flex items-end gap-2">
                  <span className="text-xs text-zinc-400">Реальный размер:</span>
                  <span className="font-mono text-sm text-emerald-400">${realPosUsd.toFixed(2)}</span>
                </div>
                <NumField
                  label="Плановая маржа, $"
                  value={sizeVal}
                  onChange={(v) => setSizes((s) => ({ ...s, [b.symbol]: v }))}
                  onSet={() => void run(`size-${b.symbol}`, () => updateConfig(b.symbol, { position_size_usd: Number(sizeVal) || 0 }), () => clearDraft(setSizes, b.symbol))}
                  disabled={busy !== null}
                  title="Плановая маржа на одну новую позицию. Позиция = маржа д плечо. 0 = использовать % от свободного депозита."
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
              {b.position && (
                <button
                  className={`mt-2 rounded border px-3 py-1.5 text-xs ${
                    b.position.direction === "LONG"
                      ? "border-emerald-500 bg-emerald-900/20 text-emerald-300"
                      : "border-red-500 bg-red-900/20 text-red-300"
                  }`}
                  disabled={busy !== null}
                  onClick={() => void run(`volume-${b.symbol}`, () => setScaleTrade(b))}
                  title="Изменить объём позиции (добавить / уменьшить), как на вкладке сделок"
                >
                  Объём
                </button>
              )}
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
              <th className="pr-3">margin_usd (позиция = ×плечо)</th><th className="pr-3">pos_usd (реал)</th>
              <th className="pr-3" title="Стоп-лосс открытой позиции">Стоп (SL)</th>
              <th className="pr-3" title="Тейк-профит 1 открытой позиции">Тейк 1 (TP1)</th>
              <th className="pr-3" title="Тейк-профит 2 открытой позиции">Тейк 2 (TP2)</th>
              <th className="pr-3">free % (маржа от своб. депозита)</th>
              <th className="pr-3">протухание, мин</th>
              <th className="pr-3" title="Через сколько минут позиция перестаёт занимать слот max_positions (не закрывается)">слот, мин</th>
              <th className="pr-3" title="Изменить объём позиции (добавить / уменьшить)">Объём</th>
              <th className="pr-3">save / actions</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((b) => {
              const armed = Boolean(Number(b.armed ?? 0));
              const sizeVal = sizes[b.symbol] ?? String(b.position_size_usd ?? 0);
              const pctVal = pcts[b.symbol] ?? String(b.position_size_pct ?? 1);
                            const pos = b.position;
              const realPosUsd = pos && Number(pos.total_qty) > 0
                ? Number(pos.total_qty) * Number(b.current_price ?? pos.entry_price ?? 0)
                : 0;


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
                      value={tradeModes[b.symbol] ?? b.trade_mode ?? "manual"}
                      onChange={(e) => setTradeModes((s) => ({ ...s, [b.symbol]: e.target.value }))}
                      className="rounded border border-zinc-700 bg-zinc-900 px-1 py-1 sm:py-0.5"
                      title="manual — входы только вручную/по relay, auto — по сигналам стратегии. Применяется по кнопке Save."
                    >
                      <option value="manual">manual</option>
                      <option value="auto">auto</option>
                    </select>
                  </td>
                  <td className="pr-3">
                    {(() => {
                      const cm = chainModes[b.symbol] ?? String(b.chain_mode ?? "off");
                      const isX2 = cm === "fee_addon_x2";
                      return (
                        <select
                          value={cm}
                          onChange={(e) => setChainModes((s) => ({ ...s, [b.symbol]: e.target.value }))}
                          className={`rounded border px-1 py-1 font-mono text-[11px] sm:py-0.5 ${isX2 ? "border-yellow-500 bg-yellow-900/30 text-yellow-300" : "border-zinc-700 bg-zinc-900 text-zinc-400"}`}
                          title="chain_mode: off — обычная логика; fee_addon_x2 — удвоение позиции на каждом шаге реверс-цепочки. Применяется по кнопке Save."
                        >
                          <option value="off">off</option>
                          <option value="fee_addon_x2">2x</option>
                        </select>
                      );
                    })()}
                  </td>
                  <td className="pr-3">
                    <select
                      value={maxChainLegs[b.symbol] ?? String(b.max_chain_legs ?? 4)}
                      onChange={(e) => setMaxChainLegs((s) => ({ ...s, [b.symbol]: e.target.value }))}
                      className="rounded border border-zinc-700 bg-zinc-900 px-1 py-1 sm:py-0.5 font-mono text-[11px]"
                      title="max_chain_legs: макс. число ног реверс-цепочки"
                    >
                      <option value="0">0∞</option>
                      <option value="1">1</option>
                      <option value="2">2</option>
                      <option value="3">3</option>
                      <option value="4">4</option>
                      <option value="5">5</option>
                    </select>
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
                  <td className="pr-3 text-xs font-mono text-zinc-400">
                    ${realPosUsd.toFixed(2)}
                  </td>
                  <td className={`pr-3 font-mono ${pos?.sl_price != null ? "text-red-300" : "text-zinc-600"}`} title="Стоп-лосс">
                    {pos?.sl_price != null ? fmtPrice(pos.sl_price) : "—"}
                  </td>
                  <td className={`pr-3 font-mono ${pos?.tp1_price != null ? "text-emerald-300" : "text-zinc-600"}`} title="Тейк-профит 1">
                    {pos?.tp1_price != null ? fmtPrice(pos.tp1_price) : "—"}
                  </td>
                  <td className={`pr-3 font-mono ${pos?.tp2_price != null ? "text-emerald-300" : "text-zinc-600"}`} title="Тейк-профит 2">
                    {pos?.tp2_price != null ? fmtPrice(pos.tp2_price) : "—"}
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
                    {b.position && (
                      <button
                        className={`rounded border px-2 py-1 sm:py-0.5 font-mono text-[11px] ${
                          b.position.direction === "LONG"
                            ? "border-emerald-500 bg-emerald-900/20 text-emerald-300"
                            : "border-red-500 bg-red-900/20 text-red-300"
                        }`}
                        disabled={busy !== null}
                        onClick={() => void run(`volume-${b.symbol}`, () => setScaleTrade(b))}
                        title="Изменить объём позиции (добавить / уменьшить)"
                      >
                        Объём
                      </button>
                    )}
                  </td>
                  <td className="pr-3">
                    <div className="flex items-center gap-1">
                      <button
                        className="rounded border border-emerald-600 px-2 py-1 text-emerald-300 hover:bg-emerald-900/30 disabled:opacity-50 sm:py-0.5"
                        disabled={busy !== null}
                        onClick={() => saveBot(b)}
                        title="Сохранить все поля этого бота: trade_mode, chain_mode, маржу, протухание, слот"
                      >
                        {busy === `save-${b.symbol}` ? "..." : "Save"}
                      </button>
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
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>

    {scaleTrade && (
      <ScaleVolumeModal bot={scaleTrade} onClose={() => setScaleTrade(null)} />
    )}
    </LivePanelErrorBoundary>
  );
}
