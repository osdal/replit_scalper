"""Загрузка конфига trend-сервиса (веса и пороги только из JSON)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.json")


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError(f"trend config must be an object: {cfg_path}")
    # Проверяем ключевые блоки, чтобы опечатка в конфиге не всплыла посреди работы.
    for key in ("service", "exchange", "indicators", "thresholds", "weights", "auto_mode"):
        if key not in cfg:
            raise ValueError(f"trend config missing block '{key}': {cfg_path}")
    trend_w = cfg["weights"].get("trend", {})
    if abs(sum(float(v) for v in trend_w.values()) - 100.0) > 1e-6:
        raise ValueError("weights.trend must sum to 100")
    return cfg
