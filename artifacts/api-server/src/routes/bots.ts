import { Router } from "express";
import { db, botsTable, clientsTable } from "@workspace/db";
import { and, eq, getTableColumns, inArray } from "drizzle-orm";
import { spawn, exec, execFile, execSync, type ChildProcess } from "child_process";
import { promisify } from "util";
import path from "path";
import fs from "fs";
import yaml from "js-yaml";
import { fileURLToPath } from "url";
import {
  BOT_DIR,
  BOT_CONFIG_DIR,
  BOT_LOG_DIR,
  BOT_ENV,
  botKeyOf,
  configPath,
  configPathForBot,
  statePath,
  statePathForBot,
  lockPrefix,
} from "../botPaths";
import { loadClientCredentials } from "../lib/keystore";

const execAsync = promisify(exec);
const execFileAsync = promisify(execFile);
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const router = Router();
const botProcesses: Map<string, ChildProcess> = new Map();

// Символы, которые ОПЕРАТОР (или авто-режим) запустил и не останавливал.
// Периодический авто-рестарт (restartDesiredBots) поднимает только их и
// работает лишь в авто-режиме: в ручном запускает только оператор.
const desiredRunning = new Set<string>();

/**
 * Обновляет config_<symbol>.yaml через отдельный Python-процесс.
 * Node.js не может импортировать .py файлы как модули — update_yaml_config()
 * живёт в bot/config.py и вызывается здесь через CLI-обёртку
 * bot/update_config_cli.py, которой параметры передаются как JSON через stdin
 * (тот же паттерн, что уже используется для backtest_runner.py).
 */
function updateYamlConfig(symbol: string, params: Record<string, unknown>): Promise<void> {
  return new Promise((resolve, reject) => {
    const proc = spawn("python", ["update_config_cli.py", symbol, BOT_CONFIG_DIR], { cwd: BOT_DIR, windowsHide: true });

    let output = "";
    let error = "";
    proc.stdout.on("data", (d) => (output += d));
    proc.stderr.on("data", (d) => (error += d));

    proc.on("close", () => {
      try {
        const parsed = JSON.parse(output.trim());
        if (parsed.error) {
          reject(new Error(parsed.error));
        } else {
          resolve();
        }
      } catch {
        reject(new Error(error || "update_config_cli.py produced no parseable output"));
      }
    });

    proc.on("error", (err) => reject(err));

    proc.stdin.write(JSON.stringify(params));
    proc.stdin.end();
  });
}

// Кэш перебора процессов: один PowerShell на пачку вызовов.
// Без него каждый findBotPid — отдельный O(все процессы) вызов PowerShell,
// из-за чего старт/авто-рестарт 40 ботов длился минуты.
let botPidCache: { at: number; map: Map<string, number> } | null = null;

// Резолвнутый интерпретатор python с зависимостями бота (кэш на процесс API).
let cachedPythonCmd: string | null = null;

async function getAllBotPidsCached(ttlMs = 3000): Promise<Map<string, number> | null> {
  const now = Date.now();
  if (botPidCache && now - botPidCache.at < ttlMs) return botPidCache.map;
  const map = await tryFindAllBotPids();
  if (map !== null) botPidCache = { at: now, map };
  return map;
}

// Найти PID процесса бота по bot_key (для клиента №1 = lower(symbol)).
async function findBotPid(symbol: string, botKey?: string | null): Promise<number | null> {
  const m = await getAllBotPidsCached();
  if (m === null) return null;
  return m.get(botKeyOf(symbol, botKey)) ?? null;
}

/**
 * Возвращает Map<bot_key, pid> для всех запущенных ботов текущего окружения.
 * `null` означает, что список процессов получить НЕ удалось (в отличие от
 * пустой map = «ботов нет»). Это важно для reconcile: при сбое опроса мы не
 * должны ложно помечать живых ботов остановленными.
 *
 * Ключ — bot_key, а не symbol: у двух клиентов может быть один символ.
 * Легаси-конфиг `config_tao.yaml` даёт bot_key `taousdt` (как в БД у
 * клиента №1); per-client конфиг `clients/2/c2_taousdt.yaml` — `c2_taousdt`.
 */
export async function tryFindAllBotPids(): Promise<Map<string, number> | null> {
  const pidByKey = new Map<string, number>();
  const consider = (cmd: string, pid: number) => {
    if (!cmd.includes("main.py")) return;
    if (!cmd.includes(BOT_CONFIG_DIR)) return;
    if (!Number.isFinite(pid) || pid <= 0) return;
    const perClient = cmd.match(/clients[\/\\]\d+[\/\\]([a-z0-9_]+)\.yaml/);
    const legacy = cmd.match(/config_([a-z0-9]+)\.yaml/);
    const key = perClient
      ? perClient[1].toLowerCase()
      : legacy
        ? legacy[1].toLowerCase() + "usdt"
        : null;
    if (!key) return;
    pidByKey.set(key, pid);
  };
  try {
    if (process.platform === "win32") {
      const { stdout } = await execAsync(
        `powershell -Command "Get-CimInstance -ClassName Win32_Process -Filter \\\"Name='python.exe'\\\" | Select-Object ProcessId,CommandLine | ConvertTo-Json"`,
        { windowsHide: true },
      );
      // Пустой stdout = процессов нет (валидная пустая map). Неразобранный
      // непустой stdout = сбой опроса: возвращаем null (unknown), чтобы
      // reconcile не пометил живых ботов остановленными.
      const text = stdout.trim();
      let raw: unknown = null;
      if (text) {
        try { raw = JSON.parse(text); } catch { return null; }
      }
      const processes = Array.isArray(raw) ? raw : raw ? [raw] : [];
      for (const proc of processes as Array<Record<string, unknown>>) {
        consider((proc.CommandLine as string) || "", parseInt(String(proc.ProcessId)));
      }
    } else {
      const { stdout } = await execAsync("ps -eo pid=,args=", { windowsHide: true });
      for (const line of stdout.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        const pid = parseInt(trimmed.split(/\s+/)[0]);
        consider(trimmed, pid);
      }
    }
    return pidByKey;
  } catch {
    return null;
  }
}

async function findAllBotPids(): Promise<Map<string, number>> {
  return (await tryFindAllBotPids()) ?? new Map<string, number>();
}

/**
 * Периодически сверяет is_running в БД с реально живыми процессами ботов.
 * Если процесс исчез (упал/самоостановился, а событие exit было потеряно —
 * например, при рестарте API), бот помечается остановленным и снимается
 * stop_requested, чтобы дашборд снова дал нажать Start. Источник правды —
 * список процессов: при неудачном опросе (`null`) ничего не меняем, чтобы не
 * пометить живых ботов остановленными ложно.
 *
 * ВАЖНО: наличие процесса важнее свежести heartbeat — при временной пропаже
 * данных (WS/REST) бот остаётся жив и не шлёт heartbeat, но останавливать его
 * в дашборде нельзя.
 */
export async function reconcileBotRunningStates(): Promise<string[]> {
  const stopped: string[] = [];
  const alive = await tryFindAllBotPids();
  if (alive === null) return stopped;
  try {
    const bots = await db.select().from(botsTable);
    for (const bot of bots) {
      if (!bot.is_running) {
        // Уже остановлен: снимаем залипший stop_requested, чтобы UI не показывал STOPPING.
        if (bot.stop_requested) {
          await db.update(botsTable)
            .set({ stop_requested: false, updated_at: new Date().toISOString() })
            .where(eq(botsTable.symbol, bot.symbol));
        }
        continue;
      }
      if (alive.has(botKeyOf(bot.symbol, bot.bot_key))) continue;
      await db.update(botsTable)
        .set({
          is_running: false,
          stop_requested: false,
          stop_reason: bot.stop_reason || "process_exited",
          updated_at: new Date().toISOString(),
        })
        .where(eq(botsTable.symbol, bot.symbol));
      stopped.push(bot.symbol);
      console.log(`[reconcile] ${bot.symbol}: no live process — marked stopped`);
    }
  } catch (e) {
    console.warn(`[reconcile] failed: ${String(e)}`);
  }
  return stopped;
}

function autoRestartEnabled(): boolean {
  return String(process.env.AUTO_RESTART_BOTS ?? "true").toLowerCase() !== "false";
}

// Когда и сколько раз авто-поднимали символ (анти-цикл для вечно падающих).
const autoRestartHistory = new Map<string, number[]>();

/**
 * Периодический авто-рестарт: поднимает только символы из desiredRunning
 * (их оператор запускал и не останавливал), если процесс умер. Троттлинг на
 * символ (интервал + лимит попыток в окне), чтобы не было цикла рестартов.
 * Уважает AUTO_RESTART_BOTS (в live он false).
 */
export async function restartDesiredBots(): Promise<string[]> {
  const restarted: string[] = [];
  if (!autoRestartEnabled() || desiredRunning.size === 0) return restarted;
  const alive = await tryFindAllBotPids();
  if (alive === null) return restarted; // не смогли опросить процессы — не рискуем
  const now = Date.now();
  const cooldown = Number(process.env.AUTO_RESTART_DEAD_COOLDOWN_MS ?? 90_000);
  const windowMs = Number(process.env.AUTO_RESTART_WINDOW_MS ?? 1_800_000);
  const maxAttempts = Number(process.env.AUTO_RESTART_MAX_ATTEMPTS ?? 5);
  for (const symbol of Array.from(desiredRunning)) {
    try {
      const [bot] = await db.select().from(botsTable).where(eq(botsTable.symbol, symbol));
      if (!bot) { desiredRunning.delete(symbol); continue; }
      // Проверяем по bot_key: одинаковый символ у разных клиентов — разные процессы.
      if (alive.has(botKeyOf(symbol, bot.bot_key))) continue;
      if (!bot.armed || bot.stop_requested) continue;
      const hist = (autoRestartHistory.get(symbol) ?? []).filter(t => now - t < windowMs);
      if (hist.length && now - hist[hist.length - 1] < cooldown) {
        autoRestartHistory.set(symbol, hist);
        continue;
      }
      if (hist.length >= maxAttempts) {
        autoRestartHistory.set(symbol, hist);
        console.warn(`[auto-restart] ${symbol}: throttled (${hist.length} attempts in window)`);
        continue;
      }
      hist.push(now);
      autoRestartHistory.set(symbol, hist);
      const r = await startBotProcess(symbol);
      if (r.ok) {
        restarted.push(symbol);
        console.log(`[auto-restart] ${symbol}: dead → restarted (pid=${r.pid})`);
      } else {
        console.warn(`[auto-restart] ${symbol}: restart failed — ${r.message}`);
      }
    } catch (e) {
      console.warn(`[auto-restart] ${symbol}: error ${String(e)}`);
    }
  }
  return restarted;
}

// Убить процесс по PID
async function killPid(pid: number): Promise<void> {
  try {
    if (process.platform === "win32") {
      await execAsync(`taskkill /PID ${pid} /F`, { windowsHide: true });
    } else {
      process.kill(pid, "SIGKILL");
    }
  } catch (e) {
    // процесс уже завершён
  }
}

router.get("/", async (_req, res) => {
  try {
    const bots = await db.select().from(botsTable);
    res.json(bots.map(b => ({
      ...b,
      position: b.position ? JSON.parse(b.position as string) : null,
      llm_status: b.llm_status ? JSON.parse(b.llm_status as string) : null,
    })));
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

router.get("/:symbol", async (req, res) => {
  try {
    const [bot] = await db.select().from(botsTable)
      .where(eq(botsTable.symbol, req.params.symbol.toUpperCase()));
    if (!bot) return res.status(404).json({ error: "Bot not found" });
    res.json({
      ...bot,
      position: bot.position ? JSON.parse(bot.position as string) : null,
      llm_status: bot.llm_status ? JSON.parse(bot.llm_status as string) : null,
    });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

router.put("/:symbol/config", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const configUpdates = { ...req.body };
    delete configUpdates.updated_at;
    delete configUpdates.is_running;
    delete configUpdates.last_heartbeat;
    delete configUpdates.current_price;
    delete configUpdates.position;
    delete configUpdates.llm_status;
    delete configUpdates.symbol;

    // В БД пишем только реальные колонки: конфиг может содержать поля, которых
    // в таблице нет (они уходят в YAML через updateYamlConfig). Без фильтра
    // drizzle сгенерировал бы UPDATE с несуществующей колонкой.
    const tableCols = getTableColumns(botsTable) as Record<string, unknown>;
    const dbUpdates: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(req.body)) {
      if (k in tableCols) dbUpdates[k] = v;
    }

    const [updated] = await db.update(botsTable)
      .set({ ...dbUpdates, updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol)).returning();
    if (!updated) return res.status(404).json({ error: "Bot not found" });

    // Синхронизируем изменения в config_<symbol>.yaml на диске — это то,
    // что реально читает Python-бот при запуске, БД для него не источник
    // правды. Если запись в YAML провалится — сообщаем об этом явно,
    // вместо того чтобы вернуть успех при несинхронизированном состоянии.
    try {
      await updateYamlConfig(symbol, configUpdates);
    } catch (yamlErr) {
      return res.status(500).json({
        error: `DB updated, but failed to write config_*.yaml: ${yamlErr}`,
        dbUpdated: updated,
      });
    }

    res.json(updated);
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

const BOT_ENV = (process.env.BOT_ENV || "live").trim().toLowerCase();
const GLOBAL_CHAIN_LEGS_FILE = process.env.MAX_CHAIN_LEGS_FILE || (
  BOT_ENV === "testnet"
    ? "/app/data/max_chain_legs_testnet.json"
    : "/app/data/max_chain_legs.json"
);

// GET /bots/config/global/max_chain_legs — глобальный лимит ног для всех ботов
router.get("/config/global/max_chain_legs", async (_req, res) => {
  try {
    const fs = await import("fs");
    const path = await import("path");
    const file = path.resolve(GLOBAL_CHAIN_LEGS_FILE);
    let value: number | null = null;
    if (fs.existsSync(file)) {
      try {
        const data = JSON.parse(fs.readFileSync(file, "utf-8"));
        value = data?.max_chain_legs ?? null;
      } catch {
        value = null;
      }
    }
    res.json({ max_chain_legs: value });
  } catch (e) {
    res.status(500).json({ error: String(e) });
  }
});

// PUT /bots/config/global/max_chain_legs — установить глобальный лимит ног для всех ботов.
// Без перезапуска ботов: значение подхватывается при следующем вызове chain_max_steps().
// 0 = без лимита; null/"" = сбросить override (вернуть per-bot значения).
router.put("/config/global/max_chain_legs", async (req, res) => {
  try {
    const raw = typeof req.body?.max_chain_legs === "string"
      ? req.body.max_chain_legs.trim()
      : req.body?.max_chain_legs;
    const fs = await import("fs");
    const path = await import("path");
    const file = path.resolve(GLOBAL_CHAIN_LEGS_FILE);
    if (raw == null || raw === "") {
      // Сбросить глобальный override — удалить файл
      if (fs.existsSync(file)) {
        fs.unlinkSync(file);
      }
      return res.json({ max_chain_legs: null, cleared: true });
    }
    const val = Number(raw);
    if (!Number.isInteger(val) || val < 0) {
      return res.status(400).json({ error: "max_chain_legs must be a non-negative integer (0 = unlimited)" });
    }
    const dir = path.dirname(file);
    if (!fs.existsSync(dir)) {
      fs.mkdirSync(dir, { recursive: true });
    }
    // Атомарная запись: бот никогда не прочитает недописанный JSON.
    const tmp = `${file}.tmp-${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify({ max_chain_legs: val }, null, 2), "utf-8");
    fs.renameSync(tmp, file);
    res.json({ max_chain_legs: val });
  } catch (e) {
    res.status(500).json({ error: String(e) });
  }
});

router.patch("/:symbol", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const body = { ...req.body };
    if (body.position && typeof body.position === "object") {
      body.position = JSON.stringify(body.position);
    }
    if (body.llm_status && typeof body.llm_status === "object") {
      body.llm_status = JSON.stringify(body.llm_status);
    }
    const [updated] = await db.update(botsTable)
      .set({ ...body, last_heartbeat: new Date().toISOString(), updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol)).returning();
    if (!updated) return res.status(404).json({ error: "Bot not found" });
    res.json(updated);
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

router.post("/refresh", async (_req, res) => {
  try {
    await reloadConfigsFromYaml();
    for (const symbol of Array.from(botProcesses.keys())) {
      const proc = botProcesses.get(symbol);
      if (proc?.killed) botProcesses.delete(symbol);
    }
    const configs = fs.readdirSync(BOT_CONFIG_DIR).filter((f: string) => /^config_\w+\.yaml$/.test(f));
    for (const file of configs) {
      const symbol = (file.replace("config_", "").replace(".yaml", "").toUpperCase() + "USDT");
      const pid = await findBotPid(symbol);
      await db.update(botsTable).set({
        is_running: !!pid,
        last_heartbeat: pid ? new Date().toISOString() : null,
      }).where(eq(botsTable.symbol, symbol));
    }
    const bots = await db.select().from(botsTable);
    res.json({ refreshed: bots.length, bots: bots.map(b => ({ symbol: b.symbol, is_running: b.is_running })) });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

export type StartBotResult = {
  ok: boolean;
  message?: string;
  pid?: number;
  /** Если задано — роут обязан ответить 500 { error } (Python не найден и т.п.). */
  error?: string;
};

/**
 * Запускает Python-бота для символа. Процесс отвязывается от api-server
 * (`detached` + `unref`) и пишет stdio в файл `logs/api_<symbol>_stdout.log`,
 * чтобы рестарт/падение api-server не рвало pipe и не убивало бота.
 * Используется роутом POST /bots/:symbol/start и авто-рестартом на старте
 * (index.ts -> autoRestartBots).
 */
export async function startBotProcess(symbol: string): Promise<StartBotResult> {
  // Проверяем не запущен ли уже (через Map или через поиск PID).
  // ВАЖНО: exitCode !== null означает, что процесс уже завершился, даже если
  // событие exit не дошло до нас (например, при рестарте API). Такой «зомби»
  // в botProcesses не должен блокировать ручной Start.
  const existingProc = botProcesses.get(symbol);
  if (existingProc && !existingProc.killed && existingProc.exitCode === null) {
    return { ok: false, message: "Bot already running (dashboard)" };
  }
  if (existingProc) {
    botProcesses.delete(symbol);
  }
  // Владелец и ключ инстанса. bot_key задаёт имена state/lock-файлов и
  // per-client конфиг; client_id — чьи ключи подставлять в окружение.
  const [botRow] = await db
    .select()
    .from(botsTable)
    .where(eq(botsTable.symbol, symbol))
    .limit(1);
  const botKey = botKeyOf(symbol, botRow?.bot_key);
  const clientId = Number(botRow?.client_id ?? 1);
  const cfgPath = botRow ? configPathForBot(botRow) : configPath(symbol);

  // Для клиента №1 допустим легаси-конфиг config_<stem>.yaml. Для остальных
  // требование жёсткое: если per-client конфига нет, бот не должен молча
  // торговать по чужому конфигу (другой клиент, другой размер/плечо).
  if (clientId !== 1 && cfgPath === configPath(symbol)) {
    return {
      ok: false,
      error: `Client #${clientId}: per-client config clients/${clientId}/${botKey}.yaml not found`,
    };
  }

  const existingPid = await findBotPid(symbol, botRow?.bot_key);
  if (existingPid) {
    // Процесс уже жив, но API по какой-то причине считает бота остановленным.
    // Не отказываем во «Start»: синхронизируем БД и считаем запуск успешным,
    // чтобы кнопка в дашборде приводила к согласованному состоянию.
    await db.update(botsTable)
      .set({ is_running: true, stop_reason: null, stop_requested: false, updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol));
    return { ok: true, message: `Bot ${symbol} already running (PID ${existingPid}) — adopted`, pid: existingPid };
  }

  // Find Python executable (результат кэшируется: проверка hasDeps — это
  // execSync с импортом pandas+binance, ~1с, и без кэша платили её на КАЖДЫЙ
  // старт бота, из-за чего массовый авто-рестарт занимал минуты).
  if (!cachedPythonCmd) {
    let pythonCmd = process.env.BOT_PYTHON || process.env.PYTHON || "";
    if (!pythonCmd) {
      if (process.platform === 'win32') {
        pythonCmd = 'python.exe';
      } else {
        pythonCmd = 'python3';
      }
    }
    // Verify the chosen python actually has the bot dependencies. If not, search
    // for one that does, because the system default may point to a pip-user/env
    // install without pandas.
    const hasDeps = (cand: string): boolean => {
      try {
        execSync(`"${cand}" -c "import pandas, binance"`, { stdio: 'pipe', windowsHide: true });
        return true;
      } catch {
        return false;
      }
    };
    if (!hasDeps(pythonCmd)) {
      // Try common explicit paths for the Python that has the deps installed.
      const candidates = [
        process.env.BOT_PYTHON,
        'C:/Users/osdal/AppData/Local/Programs/Python/Python311/python.exe',
        'C:/Python311/python.exe',
        'python',
        'python3',
      ].filter(Boolean) as string[];
      const found = candidates.find((c) => hasDeps(c));
      if (!found) {
        return { ok: false, error: "Python with bot dependencies (pandas, python-binance) not found. Check BOT_PYTHON in .env." };
      }
      pythonCmd = found;
    }
    cachedPythonCmd = pythonCmd;
  }
  const pythonCmd = cachedPythonCmd;

  const childEnv: NodeJS.ProcessEnv = {
    ...process.env,
    BOT_KEY: botKey,
    BOT_CLIENT_ID: String(clientId),
  };

  const botTag = `[BOT ${symbol}]`;
  const debugLogPath = path.join(BOT_LOG_DIR, `api_${botKey}.log`);
  const debugWrite = (msg: string) => {
    console.log(msg);
    try {
      fs.appendFileSync(debugLogPath, `${new Date().toISOString()} ${msg}\n`);
    } catch { /* ignore */ }
  };

  // Ключи клиента шифруются в client_api_keys. Если их нет (клиент №1 или
  // мастер-ключ не задан) — процесс наследует BINANCE_API_KEY/SECRET из env.
  const creds = await loadClientCredentials(clientId);
  if (creds) {
    childEnv.BINANCE_API_KEY = creds.apiKey;
    childEnv.BINANCE_API_SECRET = creds.apiSecret;
    debugWrite(`${botTag} using client #${clientId} API key (${creds.mask})`);
  }

  // stdio ребёнка направляем в файл: если api-server умрёт, закрытый pipe
  // не сломает отвязанный процесс (нет EPIPE/BrokenPipe).
  fs.mkdirSync(BOT_LOG_DIR, { recursive: true });
  const outFd = fs.openSync(
    path.join(BOT_LOG_DIR, `api_${botKey}_stdout.log`),
    "a",
  );

  let proc: ChildProcess;
  try {
    proc = spawn(pythonCmd, ["main.py", cfgPath], {
      cwd: BOT_DIR,
      detached: true,
      stdio: ["ignore", outFd, outFd],
      windowsHide: true,
      env: childEnv,
    });
  } catch (err) {
    try { fs.closeSync(outFd); } catch { /* ignore */ }
    return { ok: false, error: `Failed to spawn bot process: ${String(err)}` };
  }
  botProcesses.set(symbol, proc);
  // Отвязываем дочерний процесс: он должен пережить рестарт api-server.
  proc.unref();

  proc.on("error", (err) => {
    const msg = `${botTag} spawn error: ${err.message}`;
    debugWrite(msg);
    try { fs.closeSync(outFd); } catch { /* ignore */ }
    botProcesses.delete(symbol);
    db.update(botsTable)
      .set({ is_running: false, updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol))
      .catch(() => {});
  });
  proc.on("spawn", () => {
    debugWrite(`${botTag} process spawned (pid=${proc.pid})`);
  });
  // stdio больше не pipe, поэтому данные обработчики не срабатывают; оставлены
  // безвредными (optional chaining) на случай смены режима stdio. Дебаг-трейл
  // теперь идёт из spawn/error/exit.
  proc.stdout?.on("data", (d) => {
    const lines = d.toString().trim().split("\n");
    for (const line of lines) {
      if (line.trim()) debugWrite(`${botTag} [stdout] ${line}`);
    }
  });
  proc.stderr?.on("data", (d) => {
    const lines = d.toString().trim().split("\n");
    for (const line of lines) {
      if (line.trim()) debugWrite(`${botTag} ${line}`);
    }
  });
  proc.on("exit", async (code, signal) => {
    debugWrite(`${botTag} exited (code=${code} signal=${signal})`);
    try { fs.closeSync(outFd); } catch { /* ignore */ }
    botProcesses.delete(symbol);
    await db.update(botsTable)
      .set({ is_running: false, updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol))
      .catch(() => {});
  });

  await db.update(botsTable)
    .set({ is_running: true, stop_reason: null, stop_requested: false, stop_source: null, updated_at: new Date().toISOString() })
    .where(eq(botsTable.symbol, symbol));
  desiredRunning.add(symbol);

  return { ok: true, message: `Bot ${symbol} started`, pid: proc.pid };
}

/**
 * Мягкая остановка (Stop): бот доводит позицию и выходит сам.
 *
 * source различает, кто инициировал остановку:
 *  - "manual" — оператор; авто-режим больше НИКОГДА не поднимает этого бота;
 *  - "auto_rating" — старая версия авто-режима (рейтинг 95–100), оставлена для
 *    совместимости уже записанных значений;
 *  - "auto_trend" — авто-режим по trend-снимку; такой бот снова стартует,
 *    когда тренд вернётся в разрешённое правило.
 */
export async function requestSoftStop(
  symbol: string,
  source: "manual" | "auto_rating" | "auto_trend" = "manual",
): Promise<{ ok: boolean; message: string; pid: number | null }> {
  const upper = String(symbol ?? "").trim().toUpperCase();
  const [bot] = await db.select().from(botsTable).where(eq(botsTable.symbol, upper));
  if (!bot) return { ok: false, message: "Bot not found", pid: null };

  const proc = botProcesses.get(upper);
  const pid = proc && !proc.killed ? proc.pid : await findBotPid(upper, bot.bot_key);
  desiredRunning.delete(upper);
  if (!pid) {
    await db.update(botsTable)
      .set({
        is_running: false,
        stop_requested: false,
        position: null,
        stop_source: source,
        updated_at: new Date().toISOString(),
      })
      .where(eq(botsTable.symbol, upper));
    return { ok: false, message: "Bot not running", pid: null };
  }

  await db.update(botsTable)
    .set({ stop_requested: true, stop_source: source, updated_at: new Date().toISOString() })
    .where(eq(botsTable.symbol, upper));
  return {
    ok: true,
    message: `Graceful stop requested for ${upper} — бот доведёт позицию и выйдет`,
    pid: pid ?? null,
  };
}

router.post("/:symbol/start", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const [bot] = await db.select().from(botsTable).where(eq(botsTable.symbol, symbol));
    if (!bot) return res.status(404).json({ error: "Bot not found" });

    // Логируем длительность: «Start крутится долго» иначе не диагностируется —
    // в логе видно, сколько реально занял spawn (ps-скан, проверка зависимостей).
    const t0 = Date.now();
    const result = await startBotProcess(symbol);
    console.log(
      `[start] ${symbol} ok=${result.ok} ${Date.now() - t0}ms ` +
      `${result.error ?? result.message ?? ""}`.trim(),
    );
    if (!result.ok) {
      if (result.error) return res.status(500).json({ error: result.error });
      return res.json({ success: false, message: result.message });
    }
    return res.json({ success: true, message: result.message });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

/**
 * POST /bots/start-staggered — запуск флота батчами, чтобы не делать всплеск
 * REST-веса Binance на старте. 60 ботов подряд давали ~1500/2400 weight и
 * срабатывал наш же shed-гейт (24.11 18:31), а до этого — короткий -1003.
 *
 * Тело (необязательно): { symbols?: string[], batchSize?: number (1..20),
 * delayMs?: number (1000..120000), onlyStopped?: boolean (default true) }.
 */
router.post("/start-staggered", async (req, res) => {
  try {
    const batchSize = Math.max(1, Math.min(20, Number(req.body?.batchSize) || 10));
    const delayMs = Math.max(1000, Math.min(120_000, Number(req.body?.delayMs) || 25_000));
    let symbols: string[] = [];
    if (Array.isArray(req.body?.symbols) && req.body.symbols.length > 0) {
      symbols = req.body.symbols.map((s: unknown) => String(s).toUpperCase());
    } else {
      const rows = await db.select({ symbol: botsTable.symbol }).from(botsTable);
      symbols = rows.map((r) => String(r.symbol).toUpperCase()).sort();
    }
    if (req.body?.onlyStopped !== false) {
      const runningRows = await db.select({ symbol: botsTable.symbol })
        .from(botsTable).where(eq(botsTable.is_running, true));
      const running = new Set(runningRows.map((r) => String(r.symbol).toUpperCase()));
      symbols = symbols.filter((s) => !running.has(s));
    }
    // По умолчанию без расширения НЕ поднимаем ботов, которые не могут торговать
    // (проданы/отключены: armed=0 или relay_only=1). 24.11 такой вызов поднял
    // 6 лишних процессов вместо 60. Явный onlyTradable=false снимает фильтр.
    if (req.body?.onlyTradable !== false) {
      const tradableRows = await db.select({ symbol: botsTable.symbol })
        .from(botsTable)
        .where(and(eq(botsTable.armed, true), eq(botsTable.relay_only, false)));
      const tradable = new Set(tradableRows.map((r) => String(r.symbol).toUpperCase()));
      symbols = symbols.filter((s) => tradable.has(s));
    }

    const started: string[] = [];
    const failed: { symbol: string; reason: string }[] = [];
    for (let i = 0; i < symbols.length; i += batchSize) {
      const batch = symbols.slice(i, i + batchSize);
      const results = await Promise.all(batch.map(async (symbol) => {
        try {
          return { symbol, result: await startBotProcess(symbol) };
        } catch (e) {
          return { symbol, result: { ok: false, error: String(e) } as StartBotResult };
        }
      }));
      for (const { symbol, result } of results) {
        if (result.ok) started.push(symbol);
        else failed.push({ symbol, reason: result.error ?? result.message ?? "unknown" });
      }
      if (i + batchSize < symbols.length) {
        await new Promise<void>((resolve) => setTimeout(resolve, delayMs));
      }
    }
    console.log(
      `[start-staggered] requested=${symbols.length} started=${started.length} ` +
      `failed=${failed.length} batch=${batchSize} delay=${delayMs}ms`,
    );
    res.json({ requested: symbols.length, started, failed, batchSize, delayMs });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

// Arm/disarm: разрешение боту открывать позиции (используется в live).
router.post("/:symbol/arm", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const [updated] = await db.update(botsTable)
      .set({ armed: true, updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol)).returning();
    if (!updated) return res.status(404).json({ error: "Bot not found" });
    res.json({ success: true, symbol, armed: true });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

router.post("/:symbol/disarm", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const [updated] = await db.update(botsTable)
      .set({ armed: false, updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol)).returning();
    if (!updated) return res.status(404).json({ error: "Bot not found" });
    res.json({ success: true, symbol, armed: false });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

/**
 * Останавливает ВСЕ боты текущего окружения: и запущенные нами (botProcesses),
 * и « stray»-процессы, найденные по командной строке. Кроссплатформенно:
 * taskkill на Windows, process.kill(SIGKILL) на Linux (в Docker ps-путей нет).
 *
 * Также чистит desiredRunning — иначе restartDesiredBots (раз в 30 с) поднимет
 * только что остановленных ботов обратно, и «Stop All» будет выглядеть как
 * мгновенный рестарт. Возвращает список остановленных символов.
 */
export async function stopAllBotProcesses(): Promise<string[]> {
  const stoppedBots: string[] = [];

  // 1. Kill bots we spawned and track (dashboard-managed).
  for (const [symbol, proc] of botProcesses) {
    if (!proc.killed) {
      proc.kill();
      stoppedBots.push(symbol);
    }
  }
  botProcesses.clear();
  desiredRunning.clear();

  // 2. Kill any stray bot processes (not tracked) by their config file,
  //    but ONLY python bot processes — never a global taskkill of all python
  //    (that can kill the API/dashboard dev chain on Windows).
  //    Один вызов PowerShell забирает PID всех ботов, дальше убиваем параллельно.
  const strayPids = await findAllBotPids();
  await Promise.all(Array.from(strayPids.entries()).map(async ([symbol, pid]) => {
    const existed = botProcesses.get(symbol);
    try {
      if (process.platform === "win32") {
        await execAsync(`taskkill /PID ${pid} /F`, { windowsHide: true });
      } else {
        process.kill(pid, "SIGKILL");
      }
      if (!existed && !stoppedBots.includes(symbol)) stoppedBots.push(symbol);
    } catch { /* already gone */ }
  }));

  // 3. Clear lock files (after stopping bots).
  const lockFiles = fs.readdirSync(BOT_DIR).filter(f => f.startsWith(lockPrefix()));
  for (const lockFile of lockFiles) {
    try { fs.unlinkSync(path.join(BOT_DIR, lockFile)); } catch { /* ignore */ }
  }

  return stoppedBots;
}

router.post("/stop-all", async (_req, res) => {  try {
    // Снимок запущенных ДО остановки: после kill reconcile может ещё не успеть
    // обновить is_running, а пометить ручную остановку нужно сразу.
    const runningRows = await db.select({ symbol: botsTable.symbol })
      .from(botsTable).where(eq(botsTable.is_running, true));
    const stoppedBots = await stopAllBotProcesses();
    const symbols = [...new Set([
      ...stoppedBots.map((s) => s.toUpperCase()),
      ...runningRows.map((r) => String(r.symbol).toUpperCase()),
    ])];
    if (symbols.length > 0) {
      await db.update(botsTable)
        .set({ stop_source: "manual", updated_at: new Date().toISOString() })
        .where(inArray(botsTable.symbol, symbols));
    }
    res.json({ success: true, message: `Stopped ${stoppedBots.length} bots`, bots: stoppedBots });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

// Мягкая остановка: бот перестаёт открывать новые позиции, доводит текущую по
// своей логике (TP/SL/reverse) и сам выходит, когда станет флэт.
router.post("/:symbol/stop", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const result = await requestSoftStop(symbol, "manual");
    if (result.message === "Bot not found") {
      return res.status(404).json({ error: "Bot not found" });
    }
    res.json({ success: result.ok, message: result.message });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

// Жёсткое убийство процесса (экстренная кнопка Kill). Позиция/ордера на бирже
// остаются как есть — закрывать их нужно через kill-switch / вручную.
router.post("/:symbol/kill", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const [botKeyRow] = await db
      .select({ bot_key: botsTable.bot_key })
      .from(botsTable)
      .where(eq(botsTable.symbol, symbol))
      .limit(1);

    const proc = botProcesses.get(symbol);
    if (proc) {
      if (!proc.killed) {
        if (process.platform === "win32") {
          proc.kill();
        } else {
          proc.kill("SIGTERM");
        }
        await new Promise(resolve => setTimeout(resolve, 3000));
        if (!proc.killed) {
          if (process.platform === "win32") {
            proc.kill();
          } else {
            proc.kill("SIGKILL");
          }
        }
      }
      botProcesses.delete(symbol);
    }

    const pid = await findBotPid(symbol, botKeyRow?.bot_key);
    if (pid) {
      await killPid(pid);
    }

    if (!proc && !pid) {
      await db.update(botsTable)
        .set({ is_running: false, stop_source: "manual", updated_at: new Date().toISOString() })
        .where(eq(botsTable.symbol, symbol));
      return res.json({ success: false, message: "Bot not running" });
    }

    // State file is intentionally kept: a later Start restores the saved SL/TP
    // from state_<env>_<bot_key>.json instead of recalculating from config.
    const stateFile = statePathForBot(symbol, botKeyRow?.bot_key);
    if (fs.existsSync(stateFile)) {
      console.log(`[KILL] Keeping state file for restore: ${stateFile}`);
    }

    desiredRunning.delete(symbol);
    await db.update(botsTable)
      .set({ is_running: false, position: null, stop_requested: false, stop_source: "manual", updated_at: new Date().toISOString() })
      .where(eq(botsTable.symbol, symbol));

    res.json({ success: true, message: `Bot ${symbol} killed` });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

// DELETE /bots/:symbol — удалить бота из БД
router.delete("/:symbol", async (req, res) => {
  try {
    const symbol = req.params.symbol.toUpperCase();
    const [bot] = await db.select().from(botsTable).where(eq(botsTable.symbol, symbol));
    if (!bot) return res.status(404).json({ error: "Bot not found" });
    
    // Stop if running
    const proc = botProcesses.get(symbol);
    if (proc && !proc.killed) { proc.kill(); }
    botProcesses.delete(symbol);
    desiredRunning.delete(symbol);
    
    await db.delete(botsTable).where(eq(botsTable.symbol, symbol));
    res.json({ success: true, message: `Bot ${symbol} deleted` });
  } catch (e) { res.status(500).json({ error: String(e) }); }
});

export async function reloadConfigsFromYaml(): Promise<void> {
  if (!fs.existsSync(BOT_CONFIG_DIR)) {
    throw new Error(`Bot config directory not found: ${BOT_CONFIG_DIR}`);
  }
  const configs = fs.readdirSync(BOT_CONFIG_DIR).filter((f: string) => /^config_\w+\.yaml$/.test(f) && f !== "config.yaml");
  
  for (const file of configs) {
    const raw = yaml.load(fs.readFileSync(path.join(BOT_CONFIG_DIR, file), "utf8")) as Record<string, unknown>;
    const symbol = (raw.symbol as string).toUpperCase();
    const [existing] = await db.select().from(botsTable).where(eq(botsTable.symbol, symbol));
    const values = {
      mode:             (raw.mode as string) || "live",
      timeframe:        raw.timeframe as string,
      leverage:         raw.leverage as number,
      risk_pct:         raw.risk_pct as number,
      sl_pct:           raw.sl_pct as number,
      tp1_pct:          raw.tp1_pct as number,
      tp1_close_pct:    raw.tp1_close_pct as number,
      tp2_pct:          raw.tp2_pct as number,
      ema_fast:         raw.ema_fast as number,
      ema_slow:         raw.ema_slow as number,
      volume_ma_period: raw.volume_ma_period as number,
      volume_multiplier: raw.volume_multiplier as number,
      htf_enabled:      (raw.htf_enabled as boolean) || false,
      htf_timeframe:    (raw.htf_timeframe as string) || null,
      htf_ema_fast:     (raw.htf_ema_fast as number) || null,
      htf_ema_slow:     (raw.htf_ema_slow as number) || null,
      htf2_enabled:     (raw.htf2_enabled as boolean) || false,
      htf2_timeframe:   (raw.htf2_timeframe as string) || null,
      htf2_ema_fast:    (raw.htf2_ema_fast as number) || null,
      htf2_ema_slow:    (raw.htf2_ema_slow as number) || null,
      auto_mode:        (raw.auto_mode as boolean) ?? true,
      paper_balance:    (raw.paper_balance as number) || 1000,
      log_file:         raw.log_file as string,
      trade_mode:       (raw.trade_mode as string) || "manual",
      position_size_usd: (raw.position_size_usd as number) || 0,
      position_size_pct: (raw.position_size_pct as number) ?? 1,
      reverse_chain_max: (raw.reverse_chain_max as number) ?? 10,
      max_position_notional_usd: (raw.max_position_notional_usd as number) || 0,
      max_position_pct_equity: (raw.max_position_pct_equity as number) || 0,
      chain_mode: (raw.chain_mode as string) || "off",
      updated_at:       new Date().toISOString(),
    };
    if (existing) {
      await db.update(botsTable).set(values).where(eq(botsTable.symbol, symbol));
    } else {
      // Инстанс бота: bot_key = lower(symbol) для клиента №1. Позже для
      // мульти-клиента ключ будет включать client_id (c2_btcusdt).
      const [owner] = await db
        .select({ id: clientsTable.id })
        .from(clientsTable)
        .where(eq(clientsTable.email, "system@local"))
        .limit(1);
      await db.insert(botsTable).values({
        bot_key: symbol.toLowerCase(),
        client_id: Number(owner?.id ?? 1),
        symbol, is_running: false, position: null, armed: BOT_ENV !== "live", relay_only: BOT_ENV === "live", ...values,
      });
    }
  }
}

export async function stopAllBots(): Promise<void> {
  const symbols = Array.from(botProcesses.keys());
  // SIGTERM first (Windows: use kill() without signal)
  for (const symbol of symbols) {
    const proc = botProcesses.get(symbol);
    if (proc && !proc.killed) {
      if (process.platform === "win32") {
        proc.kill();
      } else {
        proc.kill("SIGTERM");
      }
    }
    botProcesses.delete(symbol);
  }
  // Wait for SIGTERM to take effect. 3с не хватало: обработчик только выставляет
  // asyncio.Event, а задачи спят до 60с, поэтому боты не успевали сохранить state
  // и снять ордера до SIGKILL. 8с по умолчанию, 0..30с настраивается.
  const rawGraceMs = Number(process.env.STOP_ALL_GRACE_MS);
  const graceMs = Number.isFinite(rawGraceMs) && rawGraceMs >= 0
    ? Math.min(30_000, rawGraceMs)
    : 8_000;
  await new Promise(resolve => setTimeout(resolve, graceMs));
  // Force kill any survivors and clean up state files
  for (const symbol of symbols) {
    const proc = botProcesses.get(symbol);
    if (proc && !proc.killed) {
      if (process.platform === "win32") {
        proc.kill();
      } else {
        proc.kill("SIGKILL");
      }
    }
    const stateFile = statePath(symbol);
    try { if (fs.existsSync(stateFile)) fs.unlinkSync(stateFile); } catch {}
  }
  const configFiles = fs.readdirSync(BOT_CONFIG_DIR).filter((f: string) => /^config_\w+\.yaml$/.test(f));
  for (const file of configFiles) {
    const symbol = file.replace("config_", "").replace(".yaml", "").toUpperCase() + "USDT";
    const pid = await findBotPid(symbol);
    if (pid) {
      try { if (process.platform === "win32") { await execAsync(`taskkill /PID ${pid} /F`, { windowsHide: true }); } else { process.kill(pid, "SIGKILL"); } } catch {}
    }
  }
  await db.update(botsTable).set({ is_running: false, position: null, updated_at: new Date().toISOString() });
}

export default router;
