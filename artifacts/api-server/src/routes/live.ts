import { Router } from "express";
import { spawn } from "child_process";
import fs from "fs";
import path from "path";
import { db, botsTable, tradesTable } from "@workspace/db";
import { and, eq, sql } from "drizzle-orm";
import { BOT_DIR, BOT_ENV } from "../botPaths";
import { binanceRequest, syncBinanceTime } from "../grid-orders-lib";
import { getLiveAccount, getWalletBalanceUsd } from "../lib/account-balance";
import {
  dailyRiskSnapshot,
  dayKey,
  resetBaselineTo,
  resolvePositionLossPct,
} from "../lib/dailyRisk";
import { dailyLossEnabled } from "../lib/dailyLossFlag";
import { startBotProcess, stopAllBots } from "./bots";

const router = Router();

/**
 * Состояние kill-switch переживает рестарт контейнера: иначе после перезапуска
 * API флаг `dailyLossTripped` сбрасывался бы и боты могли снова открывать входы
 * в тот же день, уже потеряв дневной лимит.
 */
const TRIP_FILE = path.resolve(
  BOT_DIR, "..", "data", `live_daily_loss_state_${BOT_ENV}.json`,
);

type TripState = { day: string; tripped: boolean; symbols: string[] };

function loadTripState(): TripState {
  try {
    const raw = JSON.parse(fs.readFileSync(TRIP_FILE, "utf8")) as Partial<TripState>;
    return {
      day: String(raw?.day ?? ""),
      tripped: Boolean(raw?.tripped),
      symbols: Array.isArray(raw?.symbols) ? raw.symbols.map((s) => String(s).toUpperCase()) : [],
    };
  } catch {
    return { day: "", tripped: false, symbols: [] };
  }
}

function saveTripState(state: TripState): void {
  try {
    fs.mkdirSync(path.dirname(TRIP_FILE), { recursive: true });
    fs.writeFileSync(TRIP_FILE, JSON.stringify(state, null, 2));
  } catch (e) {
    console.error("[live] trip state save failed:", String(e));
  }
}

let tripState = loadTripState();
// Флаг активен только в «свой» день: на смене дня лимит снова доступен.
let dailyLossTripped = tripState.tripped && tripState.day === dayKey();

/** Дневной kill-switch взведён? Авто-режим не поднимает ботов до смены дня. */
export function isDailyLossTripped(): boolean {
  return BOT_ENV === "live" && dailyLossTripped;
}

/**
 * Дневной стоп (kill-switch).
 *
 * Единая формула с гейтом входов (`lib/dailyRisk.ts`): net за день по Киеву
 * (реализованный + плавающий) против базы на начало дня × total_loss_pct.
 * При срабатывании: останавливаем ботов, закрываем позиции, запоминаем список
 * ботов (чтобы поднять их на смене дня) и состояние на диск.
 */
export async function checkDailyLossLimit(): Promise<void> {
  // Аварийный выключатель: при DAILY_LOSS_ENABLED=false не считаем лимит,
  // не останавливаем ботов и не делаем flatten.
  if (!dailyLossEnabled()) return;
  if (BOT_ENV !== "live") return;
  await checkDayRollover();
  if (dailyLossTripped) return;

  let snap: Awaited<ReturnType<typeof dailyRiskSnapshot>>;
  try {
    snap = await dailyRiskSnapshot({
      configuredUsd: Number(process.env.LIVE_DAILY_LOSS_LIMIT_USD || "0"),
    });
  } catch (e) {
    console.error("[live] daily loss snapshot failed:", String(e));
    return;
  }
  if (!Number.isFinite(snap.limit_usd) || snap.limit_usd <= 0) return;
  if (!snap.tripped) return;

  dailyLossTripped = true;

  // Кого поднимать завтра: снимок запущенных ДО остановки.
  let symbols: string[] = [];
  try {
    const rows = await db.select({ symbol: botsTable.symbol }).from(botsTable)
      .where(sql`is_running = 1`);
    symbols = rows.map((r) => String(r.symbol).toUpperCase()).filter(Boolean);
  } catch (e) {
    console.error("[live] running bots snapshot failed:", String(e));
  }

  tripState = { day: dayKey(), tripped: true, symbols };
  saveTripState(tripState);

  console.error(
    `[live] DAILY LOSS LIMIT reached: net=${snap.total.toFixed(2)} ` +
    `(realized=${snap.realized.toFixed(2)} unrealized=${snap.unrealized.toFixed(2)}) ` +
    `<= -${snap.limit_usd.toFixed(2)} (=${snap.pct}% of ${snap.baseline.toFixed(2)} ` +
    `at day start ${snap.day}, mode=${snap.mode}) — stopping all bots and flattening positions`,
  );

  const summary = await flattenAll();
  console.error(
    `[live] daily loss flatten ${summary.ok ? "OK" : "FAILED"}: ${summary.output.slice(0, 400)}`,
  );
}

/**
 * Смена дня по Киеву: снимает дневной стоп и (если боты были остановлены
 * лимитом) поднимает их автоматически. Вызывается каждую минуту из
 * checkDailyLossLimit и при старте API.
 */
export async function checkDayRollover(): Promise<void> {
  if (BOT_ENV !== "live") return;
  const today = dayKey();
  if (tripState.day === today) return;

  const wasTripped = tripState.tripped;
  const symbols = tripState.symbols;
  tripState = { day: today, tripped: false, symbols: [] };
  saveTripState(tripState);
  dailyLossTripped = false;
  if (!wasTripped) return;

  const enabled = dailyLossEnabled();
  const autoStart = enabled
    && String(process.env.DAILY_LOSS_AUTO_RESTART ?? "true").toLowerCase() !== "false";
  console.log(
    `[live] NEW DAY ${today}: daily loss limit reset` +
    (autoStart
      ? `, bulk restart skipped for ${symbols.length} bots — manual: operator starts; auto: rating tick starts`
      : enabled ? " (auto-restart disabled)" : " (daily loss disabled)"),
  );
  if (!autoStart) return;

  // Не поднимаем весь флот разом: в ручном режиме стартует только оператор,
  // в авто — рейтинговый тик (autoModeTick) и восстановление открытых позиций.
  // symbols оставлены в логе выше для диагностики.
  void symbols;
}

router.get("/daily-loss", async (_req, res) => {
  try {
    const snap = await dailyRiskSnapshot({
      configuredUsd: Number(process.env.LIVE_DAILY_LOSS_LIMIT_USD || "0"),
    });
    // wallet_balance_usd — ТЕКУЩИЙ баланс (тот же, что в /drawdown и
    // /trading/status). База на начало дня остаётся в `baseline`, от неё
    // считается лимит.
    let wallet = snap.baseline;
    let walletSource = "daily_baseline";
    try {
      const acct = await getLiveAccount();
      if (acct.wallet > 0) {
        wallet = acct.wallet;
        walletSource = "binance:totalWalletBalance";
      }
    } catch (e) {
      console.error("[live] daily-loss wallet fetch failed:", String(e));
    }
    res.json({
      bot_env: BOT_ENV,
      day: snap.day,
      limit: snap.limit_usd,
      limit_pct: snap.pct,
      limit_source: snap.mode,
      wallet_balance_usd: Number(wallet.toFixed(4)),
      wallet_source: walletSource,
      net: snap.total,
      realized: snap.realized,
      unrealized: snap.unrealized,
      baseline: snap.baseline,
      baseline_stored: snap.baseline_stored,
      transfers_usd: snap.transfers_usd,
      baseline_source: snap.baseline_source,
      remaining_usd: snap.remaining_usd,
      delta: snap.total,
      degraded: snap.degraded,
      tripped: dailyLossTripped || snap.tripped,
    });
  } catch (e) {
    res.status(500).json({ error: String(e) });
  }
});

/**
 * Ручной сброс дневного лимита: новая база = текущий equity (wallet + unrealized),
 * т.е. полный бюджет заново. Флаг снимается, состояние на диске очищается.
 */
router.post("/daily-loss/reset", async (_req, res) => {
  try {
    const snap = await dailyRiskSnapshot({
      configuredUsd: Number(process.env.LIVE_DAILY_LOSS_LIMIT_USD || "0"),
    });
    const wallet = await getWalletBalanceUsd({ fresh: true });
    const baseline = await resetBaselineTo(wallet + snap.unrealized, "manual");
    dailyLossTripped = false;
    tripState = { day: dayKey(), tripped: false, symbols: [] };
    saveTripState(tripState);
    res.json({
      success: true,
      day: baseline.day,
      baseline: baseline.balance,
      net: snap.total,
      delta: 0,
      limit: snap.limit_usd,
      limit_pct: snap.pct,
      limit_source: snap.mode,
      tripped: false,
    });
  } catch (e) {
    res.status(500).json({ error: String(e) });
  }
});

type CloseAllResult = {
  symbol?: string;
  closed?: boolean;
  orderId?: number | string;
};

/** Достаёт JSON-результат close_all.py из stdout (до/после него могут быть логи). */
function parseCloseAllResults(output: string): CloseAllResult[] {
  const lines = output.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  for (let i = lines.length - 1; i >= 0; i--) {
    if (!lines[i].startsWith("{")) continue;
    try {
      const parsed = JSON.parse(lines[i]);
      if (Array.isArray(parsed?.results)) return parsed.results as CloseAllResult[];
    } catch { /* ищем следующий JSON */ }
  }
  return [];
}

async function patchLocalTrade(id: number, data: Record<string, unknown>): Promise<void> {
  const base = `http://127.0.0.1:${process.env.PORT || "5001"}/api`;
  let lastErr: unknown = null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const res = await fetch(`${base}/trades/${id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
        signal: AbortSignal.timeout(10_000),
      });
      if (res.ok) return;
      const text = await res.text().catch(() => "");
      throw new Error(`PATCH /trades/${id} -> ${res.status} ${text.slice(0, 200)}`);
    } catch (e) {
      lastErr = e;
      if (attempt < 3) await new Promise((r) => setTimeout(r, attempt * 300));
    }
  }
  throw lastErr instanceof Error ? lastErr : new Error(String(lastErr));
}

/**
 * После close_all.py финализирует открытые строки trades по фактическим
 * закрывающим филлам. Боты к этому моменту уже остановлены, поэтому PATCH
 * в БД сделать некому — делаем это здесь, по orderId из результата close_all.
 * Суммы берём из userTrades: pnl = Σ realizedPnl − Σ commission (USDT).
 */
async function finalizeOpenTradesAfterFlatten(output: string): Promise<void> {
  const results = parseCloseAllResults(output);
  const orderIdsBySymbol = new Map<string, Set<string>>();
  for (const r of results) {
    if (!r?.closed || r.orderId == null || !r.symbol) continue;
    const symbol = String(r.symbol).toUpperCase();
    if (!orderIdsBySymbol.has(symbol)) orderIdsBySymbol.set(symbol, new Set());
    orderIdsBySymbol.get(symbol)!.add(String(r.orderId));
  }
  for (const [symbol, orderIds] of orderIdsBySymbol) {
    try {
      const fills: any[] = [];
      for (const orderId of orderIds) {
        const raw = await binanceRequest("GET", "/fapi/v1/userTrades", {
          symbol,
          orderId: Number(orderId),
          limit: 1000,
        });
        if (Array.isArray(raw)) fills.push(...raw);
      }
      if (fills.length === 0) {
        console.warn(`[live] close-all finalize ${symbol}: no userTrades for orders ${[...orderIds].join(",")}`);
        continue;
      }
      let closeQty = 0;
      let closeNotional = 0;
      let commission = 0;
      let realized = 0;
      let lastFillMs = 0;
      let closeSide = "";
      for (const f of fills) {
        const q = Number(f?.qty) || 0;
        const p = Number(f?.price) || 0;
        if (q <= 0 || p <= 0) continue;
        closeQty += q;
        closeNotional += q * p;
        if (String(f?.commissionAsset || "").toUpperCase() === "USDT") {
          commission += Number(f?.commission) || 0;
        }
        realized += Number(f?.realizedPnl) || 0;
        lastFillMs = Math.max(lastFillMs, Number(f?.time) || 0);
        if (!closeSide && f?.side) closeSide = String(f.side).toUpperCase();
      }
      if (closeQty <= 0) {
        console.warn(`[live] close-all finalize ${symbol}: zero fill qty`);
        continue;
      }
      const exitPrice = closeNotional / closeQty;
      const netPnl = Math.round((realized - commission) * 1e8) / 1e8;
      const exitTime = lastFillMs > 0
        ? new Date(lastFillMs).toISOString()
        : new Date().toISOString();
      const expectedDir = closeSide === "SELL" ? "LONG" : closeSide === "BUY" ? "SHORT" : "";
      const openTrades = await db
        .select()
        .from(tradesTable)
        .where(and(eq(tradesTable.is_open, true), eq(tradesTable.symbol, symbol)));
      if (openTrades.length === 0) continue;
      // Активная строка — та, чьё направление и qty ближе всего к закрытому
      // объёму; при равенстве — более новая. Остальные (осиротевшие дубли)
      // закрываем нейтрально, чтобы не приписать им чужой PnL.
      const sorted = [...openTrades].sort((a, b) => {
        const dirA = expectedDir && String(a.direction).toUpperCase() === expectedDir ? 0 : 1;
        const dirB = expectedDir && String(b.direction).toUpperCase() === expectedDir ? 0 : 1;
        if (dirA !== dirB) return dirA - dirB;
        const dA = Math.abs(Number(a.qty || 0) - closeQty);
        const dB = Math.abs(Number(b.qty || 0) - closeQty);
        if (Math.abs(dA - dB) > 1e-9) return dA - dB;
        return Number(b.id) - Number(a.id);
      });
      const primary = sorted[0];
      await patchLocalTrade(Number(primary.id), {
        exit_price: exitPrice,
        pnl: netPnl,
        commission,
        exit_reason: "close_all",
        exit_time: exitTime,
        is_open: false,
        status: "closed",
      });
      console.log(
        `[live] close-all finalized trade #${primary.id} ${symbol}: ` +
        `exit=${exitPrice} qty=${closeQty} pnl=${netPnl} commission=${commission}`,
      );
      for (const extra of sorted.slice(1)) {
        await patchLocalTrade(Number(extra.id), {
          exit_reason: "stale_close",
          exit_time: new Date().toISOString(),
          is_open: false,
          status: "closed",
          pnl: 0,
        });
        console.warn(
          `[live] close-all closed extra stale trade #${extra.id} ${symbol} with neutral pnl`,
        );
      }
    } catch (e) {
      // Ошибка финализации не отменяет факт закрытия на бирже; логируем,
      // чтобы было видно, какую строку надо добить вручную/реконсилятором.
      console.error(`[live] close-all finalize ${symbol} failed:`, String(e));
    }
  }
}

/** Остановить всех ботов и закрыть все позиции по рынку (kill-switch/flatten). */
async function flattenAll(): Promise<{ ok: boolean; output: string }> {
  try {
    await stopAllBots();
  } catch { /* всё равно пытаемся закрыть позиции */ }
  return await new Promise<{ ok: boolean; output: string }>((resolve) => {
    let out = "";
    let settled = false;
    const done = (ok: boolean) => {
      if (!settled) {
        settled = true;
        if (ok) {
          void finalizeOpenTradesAfterFlatten(out)
            .catch((e) => console.error("[live] close-all finalize failed:", String(e)))
            .finally(() => resolve({ ok, output: out }));
        } else {
          resolve({ ok, output: out });
        }
      }
    };
    const proc = spawn("python", ["close_all.py"], {
      cwd: BOT_DIR,
      env: process.env,
      windowsHide: true,
    });
    proc.stdout?.on("data", (d) => { out += d.toString(); });
    proc.stderr?.on("data", (d) => { out += d.toString(); });
    proc.on("error", (e) => { out += String(e); done(false); });
    proc.on("close", (code) => done(code === 0));
    setTimeout(() => done(false), 120_000);
  });
}

/** Kill-switch: остановить всех ботов и закрыть все позиции по рынку. */
router.post("/close-all", async (_req, res) => {
  const summary = await flattenAll();
  res.json({ success: summary.ok, output: summary.output });
});

// ── Лимит просадки по КАЖДОЙ позиции отдельно ────────────────────────────────
// Референс — ТЕКУЩИЙ депозит = wallet balance (меняется вместе с балансом).
// Для каждой открытой позиции просадка = её открытый убыток от текущего депозита:
//   loss% = (-unrealized_position / wallet) * 100
// Если у КОНКРЕТНОЙ позиции loss% >= LIVE_MAX_DRAWDOWN_PCT — закрываем ИМЕННО её.
// Ничего не суммируется между позициями; база — всегда текущий баланс.
const lastCloseBySymbol = new Map<string, number>();

type LiveAccount = { wallet: number; upnl: number; equity: number };
async function liveAccount(): Promise<LiveAccount> {
  // Один источник счёта на весь API (см. lib/account-balance.getLiveAccount).
  return getLiveAccount();
}

type LivePosition = { symbol: string; amt: number; upnl: number; lossPct: number };

// Список открытых позиций с per-position просадкой (lossPct = -upnl/wallet*100).
async function livePositions(wallet: number): Promise<LivePosition[]> {
  const raw = await binanceRequest("GET", "/fapi/v2/positionRisk", {});
  const list = Array.isArray(raw) ? raw : [];
  const out: LivePosition[] = [];
  for (const p of list as Array<Record<string, unknown>>) {
    const amt = Number(p?.positionAmt ?? 0) || 0;
    if (Math.abs(amt) < 1e-12) continue;
    const upnl = Number(p?.unRealizedProfit ?? 0) || 0;
    const lossPct = wallet > 0 ? (-upnl / wallet) * 100 : 0;
    out.push({ symbol: String(p?.symbol || ""), amt, upnl, lossPct });
  }
  return out;
}

// Закрывает конкретный символ (close_worst.py <SYMBOL>): cancel orders + market reduceOnly.
async function closePositionSymbol(symbol: string): Promise<{ ok: boolean; output: string }> {
  return await new Promise<{ ok: boolean; output: string }>((resolve) => {
    let out = "";
    let settled = false;
    const done = (ok: boolean) => {
      if (!settled) { settled = true; resolve({ ok, output: out }); }
    };
    const proc = spawn("python", ["close_worst.py", symbol], {
      cwd: BOT_DIR,
      env: process.env,
      windowsHide: true,
    });
    proc.stdout?.on("data", (d) => { out += d.toString(); });
    proc.stderr?.on("data", (d) => { out += d.toString(); });
    proc.on("error", (e) => { out += String(e); done(false); });
    proc.on("close", (code) => done(code === 0));
    setTimeout(() => done(false), 60_000);
  });
}

export async function checkMaxDrawdown(): Promise<void> {
  // Второй ограничитель убытка позиции УДАЛЁН намеренно: риск по позиции
  // контролирует только бот (bot/cum_loss_cap.py, глобальный
  // max_position_loss_pct из dashboard). Раньше здесь раз в 20с закрывалась
  // «убыточная» позиция по per-bot position_loss_pct — это давало два разных
  // порога на один риск и закрывало позиции раньше ожидаемого.
  return;
}

/** @deprecated оставлено для истории; не вызывается. */
async function checkMaxDrawdownLegacy(): Promise<void> {
  if (BOT_ENV !== "live") return;
  try {
    await syncBinanceTime();
    const acct = await liveAccount();
    if (!(acct.wallet > 0)) return;
    const positions = await livePositions(acct.wallet);
    if (positions.length === 0) return;
    const now = Date.now();
    for (const p of positions) {
      if (p.upnl >= 0) continue;                 // только убыточные
      // Порог — per-bot `position_loss_pct` (% депозита), fallback env/5%.
      const threshold = await resolvePositionLossPct(p.symbol);
      if (!Number.isFinite(threshold) || threshold <= 0) continue;
      if (p.lossPct < threshold) continue;       // < порога — не трогаем
      const last = lastCloseBySymbol.get(p.symbol) || 0;
      if (now - last < 60_000) continue;          // не чаще раза в минуту на символ
      lastCloseBySymbol.set(p.symbol, now);
      console.error(
        `[live] POSITION DRAWDOWN ${p.lossPct.toFixed(2)}% >= ${threshold}% ` +
        `(symbol=${p.symbol} upnl=${p.upnl.toFixed(2)} wallet=${acct.wallet.toFixed(2)}) — closing`,
      );
      const res = await closePositionSymbol(p.symbol);
      console.error(`[live] close ${p.symbol} ${res.ok ? "OK" : "FAILED"}: ${res.output.slice(0, 300)}`);
    }
  } catch (e) {
    console.error("[live] drawdown check failed:", String(e));
  }
}

router.get("/drawdown", async (_req, res) => {
  // Порог — глобальный max_position_loss_pct (файл лимитов), он же в дашборде.
  const globalThreshold = await resolvePositionLossPct();
  try {
    await syncBinanceTime();
    const acct = await liveAccount();
    const positions = await livePositions(acct.wallet);
    const worst = positions.reduce(
      (a, b) => (b.lossPct > (a ? a.lossPct : -Infinity) ? b : a),
      null as LivePosition | null,
    );
    // Пороги — глобальные (max_position_loss_pct из дашборда), показываем их
    // в ответе, чтобы UI/диагностика видели, по какому проценту закрывается позиция.
    const detailed = await Promise.all(positions.map(async (p) => ({
      symbol: p.symbol,
      upnl: p.upnl,
      loss_pct: p.lossPct,
      threshold_pct: await resolvePositionLossPct(p.symbol),
    })));
    res.json({
      bot_env: BOT_ENV, wallet: acct.wallet, upnl: acct.upnl, equity: acct.equity,
      wallet_source: "binance:totalWalletBalance",
      reference: acct.wallet,
      threshold_pct: worst ? await resolvePositionLossPct(worst.symbol) : globalThreshold,
      default_threshold_pct: globalThreshold,
      enabled: true,
      drawdown_pct: worst ? worst.lossPct : 0,
      worst_symbol: worst ? worst.symbol : null,
      positions: detailed,
    });
  } catch (e) {
    res.status(500).json({ error: String(e) });
  }
});

export default router;
