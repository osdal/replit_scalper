import { Router } from "express";
import { BOT_ENV } from "../botPaths";
import { autoModeTick, getAutoMode, setAutoMode } from "../lib/autoMode";

const router = Router();

/**
 * GET /api/mode — текущий глобальный режим флота (LIVE и TESTNET независимы,
 * потому что у каждого окружения свой API-контейнер и свой файл состояния).
 */
router.get("/", (_req, res) => {
  try {
    return res.json({ ...getAutoMode(), env: BOT_ENV });
  } catch (e) {
    return res.status(500).json({ error: String(e) });
  }
});

/**
 * POST /api/mode  { mode: "manual" | "auto" }
 * Переключатель на дашборде. После включения авто сразу запускаем первый
 * проход (не ждём минутного таймера).
 */
router.post("/", (req, res) => {
  try {
    const mode = String(req.body?.mode ?? "").trim().toLowerCase();
    if (mode !== "manual" && mode !== "auto") {
      return res.status(400).json({ error: 'mode must be "manual" or "auto"' });
    }
    const state = setAutoMode(mode);
    if (mode === "auto") {
      setTimeout(() => { void autoModeTick(); }, 2_000);
    }
    return res.json({ ...state, env: BOT_ENV });
  } catch (e) {
    return res.status(500).json({ error: String(e) });
  }
});

export default router;
