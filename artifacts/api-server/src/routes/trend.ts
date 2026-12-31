import { Router } from "express";
import { BOT_ENV } from "../botPaths";
import {
  readTrendSnapshot,
  trendSnapshotUnavailableReason,
} from "../lib/trendDecision";

const router = Router();

/**
 * GET /api/trend — снимок trend-сервиса (services/trend) для текущего env.
 *
 * Только чтение: ручной режим показывает эти данные в дашборде, авто-режим
 * использует тот же снимок для старта/остановки ботов. Если файла ещё нет,
 * снимок устарел или trend-сервис не в status="ok", отдаём available/usable
 * false и причину — дашборд покажет предупреждение, а авто-режим не будет
 * делать старты/остановки.
 */
router.get("/", (_req, res) => {
  try {
    const read = readTrendSnapshot({ env: BOT_ENV });
    const snap = read.snapshot;
    return res.json({
      env: BOT_ENV,
      available: read.available,
      usable: read.usable,
      stale: read.stale,
      age_sec: read.age_sec,
      max_age_sec: read.max_age_sec,
      status: read.status,
      error: read.error,
      unavailable_reason: read.usable ? null : trendSnapshotUnavailableReason(read),
      updated_at: snap?.updated_at ?? read.updated_at ?? null,
      started_at: snap?.started_at ?? null,
      preliminary_mode: snap?.preliminary_mode ?? "A",
      timeframes: snap?.timeframes ?? { main: "4h", early: ["1h", "15m"] },
      universe: snap?.universe ?? [],
      universe_source: snap?.universe_source ?? null,
      universe_error: snap?.universe_error ?? null,
      warming_symbols: snap?.warming_symbols ?? [],
      errors: snap?.errors ?? {},
      global_errors: snap?.global_errors ?? {},
      auto_mode: read.auto_mode,
      config: snap?.config ?? {},
      stats: snap?.stats ?? {},
      symbols: snap?.symbols ?? {},
    });
  } catch (e) {
    return res.status(500).json({ error: String(e) });
  }
});

export default router;
