// Запуск (в контейнере с Node 20 без strip-types):
//   /app/artifacts/api-server/node_modules/.bin/tsx --test test/trendDecision.test.ts
//
// Проверяем чтение снимка trend-сервиса (свежесть/status/env) и чистые правила
// авто-режима: старт по закрытой 4h, мягкая остановка, early не участвует.
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  DEFAULT_TREND_AUTO_MODE,
  evaluateTrendStart,
  evaluateTrendStop,
  readTrendSnapshot,
  resolveAutoModeConfig,
  shouldStartTrendDecision,
  shouldStopTrendDecision,
  trendSnapshotUnavailableReason,
  type TrendAutoModeConfig,
  type TrendDecision,
  type TrendSnapshot,
} from "../src/lib/trendDecision.ts";

const NOW = 1_800_000_000_000; // фиксированное «сейчас» (мс)

function tmpFile(content?: string | object): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "trend-"));
  const file = path.join(dir, "trend_live.json");
  if (content !== undefined) {
    fs.writeFileSync(
      file,
      typeof content === "string" ? content : JSON.stringify(content),
      "utf8",
    );
  }
  return file;
}

function baseDecision(over: Partial<TrendDecision> = {}): TrendDecision {
  return {
    symbol: "BTCUSDT",
    time: new Date(NOW).toISOString(),
    trend: "STRONG_UP",
    trend_score: 65,
    trend_strength: 70,
    reversal_probability: 10,
    reversal_direction: "NONE",
    preliminary: false,
    signals: ["EMA bull stack"],
    recommendation: "TREND_LONG",
    ...over,
  };
}

function baseSnapshot(over: Partial<TrendSnapshot> = {}): TrendSnapshot {
  return {
    schema_version: 1,
    env: "live",
    status: "ok",
    updated_at: new Date(NOW - 5_000).toISOString(),
    updated_at_ms: NOW - 5_000,
    preliminary_mode: "A",
    timeframes: { main: "4h", early: ["1h", "15m"], recompute: "15m" },
    universe: ["BTCUSDT"],
    warming_symbols: [],
    errors: {},
    global_errors: {},
    auto_mode: { ...DEFAULT_TREND_AUTO_MODE },
    config: { snapshot_max_age_sec: 1800 },
    symbols: { BTCUSDT: baseDecision() },
    stats: {},
    ...over,
  };
}

test("отсутствующий файл снимка → available=false, usable=false, без исключения", () => {
  const file = tmpFile();
  const read = readTrendSnapshot({ file, env: "live", nowMs: NOW });
  assert.equal(read.available, false);
  assert.equal(read.usable, false);
  assert.equal(read.stale, false);
  assert.equal(read.age_sec, null);
  assert.equal(read.status, null);
  assert.equal(read.snapshot, null);
  assert.match(String(read.error), /not found/i);
  assert.match(trendSnapshotUnavailableReason(read), /not found/i);
  // дефолты авто-режима доступны даже без снимка
  assert.equal(read.auto_mode.start_score, 50);
  assert.deepEqual(read.auto_mode.allowed_trends, ["STRONG_UP", "STRONG_DOWN"]);
});

test("битый JSON / не объект → available=false с ошибкой", () => {
  const broken = readTrendSnapshot({ file: tmpFile("{oops"), env: "live", nowMs: NOW });
  assert.equal(broken.available, false);
  assert.equal(broken.usable, false);
  assert.match(String(broken.error), /failed to read/i);

  const arraySnap = readTrendSnapshot({ file: tmpFile("[1,2,3]"), env: "live", nowMs: NOW });
  assert.equal(arraySnap.available, false);
  assert.equal(arraySnap.usable, false);
  assert.match(String(arraySnap.error), /not a JSON object/i);
});

test("свежий status=ok снимок пригоден; age_sec считается по updated_at_ms", () => {
  const file = tmpFile(baseSnapshot());
  const read = readTrendSnapshot({ file, env: "live", nowMs: NOW });
  assert.equal(read.available, true);
  assert.equal(read.usable, true);
  assert.equal(read.stale, false);
  assert.equal(read.status, "ok");
  assert.equal(read.age_sec, 5);
  assert.equal(read.max_age_sec, 1800);
  assert.equal(read.snapshot?.symbols?.BTCUSDT.trend, "STRONG_UP");
  assert.equal(read.error, null);
});

test("старый снимок → stale=true, usable=false (порог из config.snapshot_max_age_sec)", () => {
  const snap = baseSnapshot({
    updated_at_ms: NOW - 1801 * 1000,
    updated_at: new Date(NOW - 1801 * 1000).toISOString(),
    config: { snapshot_max_age_sec: 1800 },
  });
  const read = readTrendSnapshot({ file: tmpFile(snap), env: "live", nowMs: NOW });
  assert.equal(read.available, true);
  assert.equal(read.stale, true);
  assert.equal(read.usable, false);
  assert.equal(read.age_sec, 1801);
  assert.match(trendSnapshotUnavailableReason(read), /stale/);

  // Явный override maxAgeSec имеет приоритет над конфигом снимка.
  const relaxed = readTrendSnapshot({ file: tmpFile(snap), env: "live", nowMs: NOW, maxAgeSec: 3600 });
  assert.equal(relaxed.stale, false);
  assert.equal(relaxed.usable, true);
  assert.equal(relaxed.max_age_sec, 3600);
});

test("свежий, но не-ok status (warming_up/error/stopped) → usable=false", () => {
  for (const status of ["warming_up", "error", "stopped"]) {
    const read = readTrendSnapshot({
      file: tmpFile(baseSnapshot({ status })),
      env: "live",
      nowMs: NOW,
    });
    assert.equal(read.available, true);
    assert.equal(read.stale, false);
    assert.equal(read.usable, false);
    assert.equal(read.status, status);
    assert.match(trendSnapshotUnavailableReason(read), new RegExp(`status=${status}`));
  }
});

test("чужая env в снимке → usable=false (защита от чтения не того окружения)", () => {
  const read = readTrendSnapshot({
    file: tmpFile(baseSnapshot({ env: "testnet" })),
    env: "live",
    nowMs: NOW,
  });
  assert.equal(read.available, true);
  assert.equal(read.usable, false);
  assert.match(String(read.error), /env mismatch/i);
});

test("fallback на updated_at ISO и mtime, если updated_at_ms отсутствует", () => {
  const iso = baseSnapshot({ updated_at_ms: undefined });
  const readIso = readTrendSnapshot({ file: tmpFile(iso), env: "live", nowMs: NOW });
  assert.equal(readIso.usable, true);
  assert.equal(readIso.age_sec, 5);

  const noTime = baseSnapshot({ updated_at_ms: undefined, updated_at: undefined });
  const file = tmpFile(noTime);
  const mtime = new Date(NOW - 30_000);
  fs.utimesSync(file, mtime, mtime);
  const readMtime = readTrendSnapshot({ file, env: "live", nowMs: NOW });
  assert.equal(readMtime.available, true);
  assert.equal(readMtime.usable, true);
  assert.equal(readMtime.age_sec, 30);
});

test("resolveAutoModeConfig: частичный снимок дополняется дефолтами, мусор игнорируется", () => {
  const cfg = resolveAutoModeConfig({
    auto_mode: {
      start_score: 60,
      start_min_strength: "bad" as unknown as number,
      allowed_trends: ["strong_up", ""],
    },
    config: {
      auto_mode: {
        start_score: 50,
        stop_max_reversal: 55,
        allowed_recommendations: [],
      },
    },
  });
  assert.equal(cfg.start_score, 60);
  assert.equal(cfg.start_min_strength, DEFAULT_TREND_AUTO_MODE.start_min_strength);
  assert.equal(cfg.stop_max_reversal, 55);
  assert.deepEqual(cfg.allowed_trends, ["STRONG_UP"]);
  assert.deepEqual(cfg.allowed_recommendations, DEFAULT_TREND_AUTO_MODE.allowed_recommendations);

  const defaults = resolveAutoModeConfig(null);
  assert.deepEqual(defaults, DEFAULT_TREND_AUTO_MODE);
});

test("старт: STRONG_UP/TREND_LONG и STRONG_DOWN/TREND_SHORT проходят", () => {
  const up = evaluateTrendStart(baseDecision(), DEFAULT_TREND_AUTO_MODE);
  assert.equal(up.ok, true);
  assert.equal(up.side, "LONG");

  const down = evaluateTrendStart(
    baseDecision({
      trend: "STRONG_DOWN",
      trend_score: -65,
      recommendation: "TREND_SHORT",
    }),
    DEFAULT_TREND_AUTO_MODE,
  );
  assert.equal(down.ok, true);
  assert.equal(down.side, "SHORT");
  assert.equal(shouldStartTrendDecision(
    baseDecision({ trend: "STRONG_DOWN", trend_score: -65, recommendation: "TREND_SHORT" }),
  ), true);
});

test("старт: пороги score/strength/reversal, preliminary, направление и списки", () => {
  // score: для long нужно >= 50, для short <= -50
  assert.equal(evaluateTrendStart(baseDecision({ trend_score: 49.9 })).ok, false);
  assert.equal(evaluateTrendStart(baseDecision({ trend_score: 50 })).ok, true);
  assert.equal(
    evaluateTrendStart(baseDecision({
      trend: "STRONG_DOWN", recommendation: "TREND_SHORT", trend_score: -49.9,
    })).ok,
    false,
  );
  assert.equal(
    evaluateTrendStart(baseDecision({
      trend: "STRONG_DOWN", recommendation: "TREND_SHORT", trend_score: -50,
    })).ok,
    true,
  );

  // strength >= 40
  assert.equal(evaluateTrendStart(baseDecision({ trend_strength: 39.99 })).ok, false);
  assert.equal(evaluateTrendStart(baseDecision({ trend_strength: 40 })).ok, true);

  // reversal < 60 (строго)
  assert.equal(evaluateTrendStart(baseDecision({ reversal_probability: 59.9 })).ok, true);
  assert.equal(evaluateTrendStart(baseDecision({ reversal_probability: 60 })).ok, false);

  // preliminary=true (early) никогда не стартует
  assert.equal(evaluateTrendStart(baseDecision({ preliminary: true })).ok, false);

  // WATCH_REVERSAL / NO_TRADE / WEAK_UP не проходят дефолтный список
  assert.equal(evaluateTrendStart(baseDecision({ recommendation: "WATCH_REVERSAL" })).ok, false);
  assert.equal(evaluateTrendStart(baseDecision({ recommendation: "NO_TRADE" })).ok, false);
  assert.equal(evaluateTrendStart(baseDecision({ trend: "WEAK_UP" })).ok, false);

  // несогласованное направление
  assert.equal(evaluateTrendStart(baseDecision({ recommendation: "TREND_SHORT" })).ok, false);
  const mismatch = evaluateTrendStart(baseDecision({ recommendation: "TREND_SHORT" }));
  assert.match(mismatch.reason, /direction mismatch/);

  // NaN / отсутствие решения
  assert.equal(evaluateTrendStart(baseDecision({ trend_score: Number.NaN })).ok, false);
  assert.equal(evaluateTrendStart(baseDecision({ trend_strength: Number.NaN })).ok, false);
  assert.equal(evaluateTrendStart(baseDecision({ reversal_probability: Number.NaN })).ok, false);
  assert.equal(evaluateTrendStart(null).ok, false);
  assert.equal(shouldStartTrendDecision(undefined), false);
});

test("старт: кастомный конфиг (свои списки/пороги) соблюдается", () => {
  const cfg: TrendAutoModeConfig = {
    start_score: 20,
    start_min_strength: 10,
    start_max_reversal: 80,
    stop_score: 10,
    stop_max_reversal: 70,
    allowed_trends: ["WEAK_UP"],
    allowed_recommendations: ["TREND_LONG"],
  };
  const d = baseDecision({
    trend: "WEAK_UP",
    trend_score: 25,
    trend_strength: 15,
    reversal_probability: 79,
  });
  assert.equal(evaluateTrendStart(d, cfg).ok, true);
  assert.equal(evaluateTrendStart({ ...d, reversal_probability: 80 }, cfg).ok, false);
  assert.equal(evaluateTrendStart({ ...d, trend_score: 19 }, cfg).ok, false);
});

test("стоп: FLAT / NO_TRADE / WATCH_REVERSAL / |score|<20 / reversal>=60", () => {
  const healthy = baseDecision({ trend: "WEAK_UP", trend_score: 25, reversal_probability: 30, recommendation: "TREND_LONG" });
  assert.equal(evaluateTrendStop(healthy).ok, false);
  assert.equal(shouldStopTrendDecision(healthy), false);

  const flat = evaluateTrendStop(baseDecision({ trend: "FLAT", trend_score: 30, recommendation: "NO_TRADE" }));
  assert.equal(flat.ok, true);
  assert.match(flat.reason, /FLAT/);
  assert.match(flat.reason, /NO_TRADE/);

  const watch = evaluateTrendStop(baseDecision({ reversal_probability: 65, recommendation: "WATCH_REVERSAL" }));
  assert.equal(watch.ok, true);
  assert.match(watch.reason, /WATCH_REVERSAL/);
  assert.match(watch.reason, /reversal=65/);

  const lowScore = evaluateTrendStop(baseDecision({
    trend: "WEAK_UP", recommendation: "TREND_LONG", trend_score: 19.9, reversal_probability: 10,
  }));
  assert.equal(lowScore.ok, true);
  assert.match(lowScore.reason, /score/);

  // ровно на границе: |20| и reversal=60 — уже стоп по reversal, но не по score
  const atStopScore = evaluateTrendStop(baseDecision({
    trend: "WEAK_UP", recommendation: "TREND_LONG", trend_score: -20, reversal_probability: 59.9,
  }));
  assert.equal(atStopScore.ok, false);

  const reversalAtBoundary = evaluateTrendStop(baseDecision({
    trend: "WEAK_UP", recommendation: "TREND_LONG", trend_score: 40, reversal_probability: 60,
  }));
  assert.equal(reversalAtBoundary.ok, true);
  assert.match(reversalAtBoundary.reason, /reversal=60/);

  // early-блок не используется для стопа, нет решения — не стоп
  assert.equal(evaluateTrendStop(baseDecision({ preliminary: true, trend: "FLAT" })).ok, false);
  assert.equal(evaluateTrendStop(null).ok, false);
});
