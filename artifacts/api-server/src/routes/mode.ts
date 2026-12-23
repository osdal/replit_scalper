import { Router } from "express";
import { BOT_ENV } from "../botPaths";
import { autoModeTick, getAutoMode, setAutoMode, type AutoMode } from "../lib/autoMode";
import { cancelPendingManualOrders } from "../lib/manualOrders";

const router = Router();
const VALID_MODES: AutoMode[] = ["semi_auto", "manual", "auto"];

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
 * POST /api/mode  { mode: "semi_auto" | "manual" | "auto" }
 * Переключатель на дашборде. После включения авто сразу запускаем первый
 * проход (не ждём минутного таймера). При выходе из ручного режима ещё не
 * исполненные ручные заявки отменяются, чтобы бот не открыл их в другом режиме.
 */
router.post("/", async (req, res) => {
  try {
    const mode = String(req.body?.mode ?? "").trim().toLowerCase();
    if (!VALID_MODES.includes(mode as AutoMode)) {
      return res.status(400).json({
        error: 'mode must be "semi_auto", "manual" or "auto"',
      });
    }
    const state = setAutoMode(mode as AutoMode);
    if (mode !== "manual") {
      await cancelPendingManualOrders("cancelled: global mode changed").catch(() => {});
    }
    if (mode === "auto") {
      setTimeout(() => { void autoModeTick(); }, 2_000);
    }
    return res.json({ ...state, env: BOT_ENV });
  } catch (e) {
    return res.status(500).json({ error: String(e) });
  }
});

export default router;
