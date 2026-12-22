import dataclasses
import os
import yaml
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Config:
    symbol: str
    timeframe: str
    leverage: int
    risk_pct: float
    sl_pct: float
    tp1_pct: float
    tp1_close_pct: float
    tp2_pct: float
    ema_fast: int
    ema_slow: int
    volume_ma_period: int
    volume_multiplier: float
    mode: str
    auto_mode: bool
    backtest_start: str
    backtest_end: str
    paper_balance: float
    log_file: str
    htf_enabled: bool = False          # Включить старший ТФ-фильтр (основной)
    htf_timeframe: str = "1h"          # Старший ТФ (основной): 1h | 4h | 1d ...
    htf_ema_fast: int = 12
    htf_ema_slow: int = 26
    htf2_enabled: bool = False         # Включить второй старший ТФ-фильтр
    htf2_timeframe: str = "15m"        # Старший ТФ (второй): 15m | 1h ...
    htf2_ema_fast: int = 12
    htf2_ema_slow: int = 26
    recovery_enabled: bool = True
    recovery_max_position_pct: float = 100.0
    fixed_qty: float = 0.0          # Fixed position size in coins (0 = use risk_pct of balance)
    margin_pct: float = 0.0         # % от депозита на маржу: margin = round(balance*pct/100, 1); position = margin*leverage (0 = disabled)
    fixed_notional_usd: float = 0.0 # Fixed MARGIN (collateral) in USD; position = margin * leverage (0 = disabled)
    fixed_risk_usd: float = 0.0     # Fixed loss in USD at SL (0 = use risk_pct of balance)
    trade_mode: str = "manual"      # manual = обычная логика стратегий; auto = последовательности (заглушка)
    position_size_usd: float = 0.0  # МАРЖА в USD (0 = выкл): позиция = margin * leverage.
                                    # Приоритетнее margin_pct/fixed_*/risk_pct; глобальный дефолт live — LIVE_DEFAULT_MARGIN_USD.
    position_size_pct: float = 1.0  # % СВОБОДНОГО депозита (availableBalance) на маржу — только live (BOT_ENV=live).
                                    # margin = free_balance * pct/100; позиция = margin * leverage.
                                    # Приоритет: ниже position_size_usd, выше LIVE_DEFAULT_MARGIN_USD/margin_pct.
                                    # 0 = выкл. По умолчанию 1%.
    adx_period: int = 14              # ADX период для расчёта силы тренда
    adx_threshold: float = 0.0        # ADX порог: сигналы при adx >= threshold (0 = фильтр отключён; тип. 20–25)
    time_profit_close_hours: float = 0.0  # Принудительно закрыть прибыльную позицию старше N часов (0 = выкл)
    max_open_per_cycle: int = 1       # Макс. новых позиций за цикл (0 = без лимита)
    # Лимиты позиций (per-bot, работают без перезапуска контейнера через дашборд):
    expired_after_minutes: int = 120  # «Протухание»: позиция старше N минут закрывается рынком при минимальном плюсе (0 = выкл).
    max_positions: int = 1            # Макс. одновременно открытых позиций (включая recovery). 0 = без лимита.
    max_positions_with_expired: int = 3  # Макс. открытых позиций включая протухшие (0 = без лимита).
    slot_release_minutes: int = 360   # Через N минут позиция перестаёт занимать слот max_positions (0 = никогда). НЕ закрывает позицию.
    signal_cooldown_min: int = 0      # Кулдаун между сигналами на один символ в минутах (0 = выкл)
    rsi_period: int = 14              # RSI период (0 = выкл)
    rsi_low: int = 30                 # RSI low threshold для LONG
    rsi_high: int = 70                # RSI high threshold для SHORT
    macd_fast: int = 12               # MACD fast EMA
    macd_slow: int = 26               # MACD slow EMA
    macd_signal: int = 9              # MACD signal line
    bb_period: int = 20               # Bollinger Bands период
    bb_std: float = 2.0               # Bollinger Bands стандартное отклонение
    enabled_presets: list[str] = None  # Список активных пресетов (None = только ema_cross)
    llm_enabled: bool = False         # Включить LLM проверку сигналов
    llm_mock: bool = False            # Мок-режим LLM (возвращает True всегда)
    llm_api_key: str = ""             # API ключ OpenRouter (основной)
    llm_model: str = "minimax/minimax-m3:free"
    llm_fallback_models: str = ""
    llm_confidence_threshold: float = 0.7
    llm_calls_per_min: int = 20
    llm_per_symbol_cooldown_min: int = 5
    llm_backoff_sec: float = 60.0
    llm_short_backoff_sec: float = 5.0
    llm_provider_retry_delay_sec: float = 1.0
    gemini_api_key: str = ""
    gemini_model: str = "gemini-flash-lite-latest"
    groq_api_key: str = ""
    groq_model: str = "groq/compound-mini"
    commission_pct: float = 0.05   # Симулируемая комиссия (Taker) в %, применяется к PnL в paper/backtest
    taker_fee_pct: float = 0.05    # Taker-комиссия в % (вход новой ноги market + консервативный выход).
                                   # Используется в unified fee-aware reverse-сайзинге (order_manager).
    maker_fee_pct: float = 0.02    # Maker-комиссия в % (справочно: лимитный выход TP). В сайзинге не участвует.
    reverse_profit_pct: float = 0.1  # Целевой профит сверх безубытка в % от notional выхода (0 = ровно ноль).
                                     # Входит в unified reverse-сайзинг как p.
    use_fixed_tp_sl: bool = False  # True = использовать фиксированные sl_pct/tp1_pct из пресета/конфига
                                   # (БЕЗ динамического ATR SL/TP). Для честного теста 1.2%/0.4% на бэктесте.
    preset_sl_pct: Optional[float] = None  # Переопределение SL пресета в % (None = использовать PRESET_CONFIG)
    preset_tp_pct: Optional[float] = None  # Переопределение TP пресета в % (None = использовать PRESET_CONFIG)
    exchange_sl_backstop_enabled: bool = True  # True = держать на бирже ШИРОКИЙ STOP_MARKET (safety-net на случай офлайна/бана)
                                               # сверх виртуального SL. Виртуальный SL (reverse-стратегия) НЕ трогается.
    exchange_sl_backstop_pct: float = 2.0      # Насколько backstop шире виртуального SL: LONG trigger = sl*(1-pct/100),
                                               # SHORT trigger = sl*(1+pct/100). 2.0 = на 2% дальше уровня SL.
    exchange_sl_backstop_working_type: str = "CONTRACT_PRICE"  # По какой цене тикает биржевой STOP_MARKET:
                                               # CONTRACT_PRICE (last price) — стоп не срабатывает от выброса mark price
                                               # на тонких парах; MARK_PRICE — защита от манипуляций тонкой книгой,
                                               # но даёт преждевременные стопы (WLFI 12.12: mark 0.006574 при
                                               # контрактной цене 0.00654). Допустимые значения: CONTRACT_PRICE|MARK_PRICE.
    reverse_breakeven_pct: float = 0.5     # % от SL, на который ставится TP обратной ноги от уровня SL:
                                           # LONG TP = sl*(1-pct/100), SHORT TP = sl*(1+pct/100). Хедж сайзится
                                           # ровно в безубыток: Qh = Qo * |E - P3| / |S - P3|.
    reverse_sl_pct: float = 1.0            # Виртуальный SL обратной ноги от её входа: reverse SHORT
                                           # sl = E_rev*(1+pct/100), reverse LONG sl = E_rev*(1-pct/100).
    # Глубина reverse-цепочки в НОГАХ, включая исходную: 4 = исходная нога +
    # до 3 разворотов (по умолчанию), 1 = без реверсов, <= 0 = без лимита.
    # Env MAX_CHAIN_LEGS перекрывает значение. Старые ключи reverse_chain_max и
    # chain_max_depth из config_*.yaml игнорируются (см. max_chain_legs()).
    max_chain_legs: int = 4
    reverse_fee_buffer_pct: float = 0.0   # Опциональная ДОП. маржа к окну безубытка сверх явных комиссий:
                                           # w = reverse_breakeven_pct + reverse_fee_buffer_pct.
                                           # Комиссии теперь учитываются явно (taker_fee_pct) в unified
                                           # сайзинге, поэтому по умолчанию 0.0.
    # --- Экспериментальный режим цепочки (per-symbol, по умолчанию выкл) ------
    chain_mode: str = "off"               # "off" | "fee_addon_x2". "fee_addon_x2": позиция k+1 =
                                           # 2 x |S_total_k| (без конфиг-капа), TP = комиссии +
                                           # addon на нотионал ПОЗИЦИИ + накопленный убыток цикла, SL = sl_pct.
    chain_addon_per_10usd: float = 0.02   # fee_addon_x2: addon USD на каждые $10 нотионала ПОЗИЦИИ
                                           # (0.02 → 0.2% позиции).
    atr_tp_multiplier: float = 2.0         # RR для ATR-стопов: TP = atr_tp_multiplier * SL (2.0 = RR 2:1)
    atr_tp_multiplier_long: Optional[float] = None  # Переопределение RR для LONG (None = atr_tp_multiplier)
    atr_tp_multiplier_short: Optional[float] = None  # Переопределение RR для SHORT (None = atr_tp_multiplier)
    atr_tp2_multiplier: float = 0.0        # TP2 (раннер) = atr_tp2_multiplier * SL. 0 = TP2 совпадает с TP1 (по умолч.)
    min_consensus: int = 1        # Минимум РАЗНЫХ стратегий, согласных на направление (1 = выкл)
    consensus_flat: Optional[int] = None   # consensus при ADX<15 (None = min_consensus)
    consensus_weak: Optional[int] = None   # consensus при ADX 15-25 (None = min_consensus)
    consensus_trend: Optional[int] = None  # consensus при ADX>=25 (None = min_consensus)
    trend_block_short: bool = False        # True = не открывать SHORT при ADX>=25 (тренд)
    block_hours_utc: list = field(default_factory=list)  # часы UTC, в которые НЕ входить (напр. [2,6,10])
    excluded_presets: list = field(default_factory=list)  # пресеты, сигналы которых не открывать
    entry_on: str = "close"       # "close" = вход по close свечи сигнала; "next_open" = по open след. свечи

    def __post_init__(self):
        valid_modes = ("live", "backtest")
        if self.mode not in valid_modes:
            raise ValueError(f"mode must be one of {valid_modes}, got: {self.mode}")
        if self.trade_mode not in ("manual", "auto"):
            raise ValueError(f"trade_mode must be 'manual' or 'auto', got: {self.trade_mode}")
        if not (0 < self.risk_pct <= 100):
            raise ValueError("risk_pct must be between 0 and 100")
        if self.sl_pct <= 0:
            raise ValueError("sl_pct must be positive")
        if self.tp1_pct <= 0 or self.tp2_pct <= 0:
            raise ValueError("tp1_pct and tp2_pct must be positive")
        if self.tp1_pct > self.tp2_pct:
            raise ValueError("tp1_pct must be less than tp2_pct")
        if not (0 < self.tp1_close_pct <= 100):
            raise ValueError("tp1_close_pct must be between 0 and 100")
        if self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be less than ema_slow")
        if self.htf_enabled and self.htf_ema_fast >= self.htf_ema_slow:
            raise ValueError("htf_ema_fast must be less than htf_ema_slow")
        if self.enabled_presets is None:
            self.enabled_presets = ["ema_cross_long", "ema_cross_short"]
        # chain_mode="fee_addon_x2" больше НЕ форсирует tp1_close_pct=100:
        # x2-формула включается только с 5-й ноги (см. chain_step_is_x2), а ноги
        # 1–4 работают по обычной логике частичных TP.


def load_config(path: str = "config.yaml") -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    valid_fields = {f.name for f in dataclasses.fields(Config)}
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return Config(**filtered)


def update_yaml_config_path(config_path: str, params: dict) -> None:
    """Обновляет параметры в конкретном YAML-файле конфига.

    В отличие от update_yaml_config(symbol, bot_dir), работает с любым путём —
    включая per-client конфиги (bot/configs/live/clients/2/c2_xxx.yaml), которые
    бот получает аргументом командной строки.
    """
    with open(config_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    valid_fields = {f.name for f in dataclasses.fields(Config)}
    for key, value in params.items():
        if key in valid_fields:
            data[key] = value
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True)


def update_yaml_config(symbol: str, params: dict, bot_dir: str = ".") -> None:
    """Обновляет параметры в YAML-файле конфига бота."""
    config_path = f"{bot_dir}/config_{symbol.replace('USDT', '').lower()}.yaml"
    update_yaml_config_path(config_path, params)


# --------------------------------------------------------------------------- #
#  Горячее перечитывание конфига (без рестарта бота).
#
#  Дашборд пишет правки в config_<symbol>.yaml (PUT /bots/:symbol/config →
#  updateYamlConfig). Раньше бот читал файл один раз при старте, поэтому
#  изменение размера позиции/лимитов начинало действовать только после
#  рестарта процесса. Теперь open_position() и фоновый watcher вызывают
#  reload_config_if_changed(): при изменении mtime/размера файла значения
#  применяются к живому объекту Config (тот же объект держат OrderManager и
#  PositionTracker).
#
#  Перечитываются только runtime-safe поля: сайзинг, потолки, уровни новых
#  позиций, риск-лимиты, reverse-параметры. Структурные поля (timeframe,
#  leverage, индикаторные периоды, режим) требуют рестарта — по ним пишем
#  предупреждение, но НЕ применяем: менять их на ходу нельзя без перестройки
#  потоков данных и настройки плеча на бирже.
# --------------------------------------------------------------------------- #

HOT_RELOAD_FIELDS = frozenset({
    # Сайзинг и потолки (то, ради чего чаще всего лезут в дашборд).
    "position_size_pct", "position_size_usd", "margin_pct", "risk_pct",
    "fixed_qty", "fixed_notional_usd", "fixed_risk_usd",
    # Уровни и фильтры входа: применяются к НОВЫМ позициям, открытую не трогают.
    "sl_pct", "tp1_pct", "tp2_pct", "tp1_close_pct", "use_fixed_tp_sl",
    "preset_sl_pct", "preset_tp_pct",
    "atr_tp_multiplier", "atr_tp_multiplier_long", "atr_tp_multiplier_short",
    "atr_tp2_multiplier",
    "min_consensus", "consensus_flat", "consensus_weak", "consensus_trend",
    "trend_block_short", "block_hours_utc", "excluded_presets", "enabled_presets",
    "adx_threshold", "time_profit_close_hours", "max_open_per_cycle",
    "signal_cooldown_min", "rsi_low", "rsi_high", "volume_multiplier", "entry_on",
    # Лимиты управления позициями.
    "expired_after_minutes", "max_positions", "max_positions_with_expired",
    "slot_release_minutes",
    # Reverse-цепочка и комиссии.
    "reverse_breakeven_pct", "reverse_sl_pct",
    "reverse_profit_pct", "reverse_fee_buffer_pct", "taker_fee_pct", "maker_fee_pct",
    "chain_mode", "chain_addon_per_10usd",
    "exchange_sl_backstop_enabled", "exchange_sl_backstop_pct",
    "exchange_sl_backstop_working_type",
    # LLM-фильтр (влияет только на новые сигналы).
    "llm_enabled", "llm_mock", "llm_confidence_threshold", "llm_calls_per_min",
    "llm_per_symbol_cooldown_min", "llm_backoff_sec", "llm_short_backoff_sec",
    "llm_provider_retry_delay_sec", "llm_model", "llm_fallback_models",
})

# Поля, которые нельзя менять на ходу (нужен рестарт процесса).
RESTART_REQUIRED_FIELDS = frozenset({
    "symbol", "timeframe", "leverage", "mode", "auto_mode", "trade_mode",
    "paper_balance", "log_file", "backtest_start", "backtest_end",
    "ema_fast", "ema_slow", "volume_ma_period", "adx_period", "rsi_period",
    "macd_fast", "macd_slow", "macd_signal", "bb_period", "bb_std",
    "htf_enabled", "htf_timeframe", "htf_ema_fast", "htf_ema_slow",
    "htf2_enabled", "htf2_timeframe", "htf2_ema_fast", "htf2_ema_slow",
    "commission_pct", "llm_api_key", "gemini_api_key", "gemini_model",
    "groq_api_key", "groq_model",
})

# (mtime_ns, size) последней успешно применённой версии файла — по абсолютному пути.
_HOT_RELOAD_STATE: dict = {}


def reload_config_if_changed(cfg: Config, path: str, logger=None, force: bool = False) -> bool:
    """Перечитывает YAML и применяет runtime-safe поля, если файл изменился.

    Возвращает True, если хотя бы одно поле было обновлено. Ошибки чтения/парсинга
    не роняют бота: старые значения остаются, попытка повторится при следующем
    вызове (mtime запоминается только после успешного применения).

    ``force=True`` игнорирует кэш mtime — используется в тестах.
    """
    if not path:
        return False
    try:
        abspath = os.path.abspath(path)
        st = os.stat(abspath)
    except OSError:
        return False

    sig = (st.st_mtime_ns, st.st_size)
    if not force and _HOT_RELOAD_STATE.get(abspath) == sig:
        return False

    try:
        fresh = load_config(abspath)
    except Exception as e:  # неполный/битый YAML (например, в момент записи)
        if logger is not None:
            logger.warning(f"[CONFIG] hot reload skipped — cannot parse {path}: {e}")
        return False

    if fresh.symbol != cfg.symbol:
        if logger is not None:
            logger.warning(
                f"[CONFIG] hot reload skipped — {path} is for {fresh.symbol}, "
                f"this process is {cfg.symbol}"
            )
        _HOT_RELOAD_STATE[abspath] = sig
        return False

    applied = []
    needs_restart = []
    for f in dataclasses.fields(Config):
        name = f.name
        old = getattr(cfg, name, None)
        new = getattr(fresh, name, None)
        if old == new:
            continue
        if name in HOT_RELOAD_FIELDS:
            setattr(cfg, name, new)
            applied.append(f"{name}={old}→{new}")
        elif name in RESTART_REQUIRED_FIELDS:
            needs_restart.append(f"{name}={old}→{new}")

    # Запоминаем версию только после успешного разбора: если файл дописывался,
    # повторная попытка случится на следующем вызове.
    _HOT_RELOAD_STATE[abspath] = sig

    if logger is not None:
        if applied:
            logger.info("[CONFIG] hot reload applied | " + ", ".join(applied))
        if needs_restart:
            logger.warning(
                "[CONFIG] changed but requires restart (not applied) | "
                + ", ".join(needs_restart)
            )
    return bool(applied)


# --------------------------------------------------------------------------- #
#  Reverse-chain helpers: ступенчатая цель и виртуальный SL по шагу цепочки.
# --------------------------------------------------------------------------- #
def _reverse_step_doubling() -> bool:
    return os.getenv("REVERSE_STEP_DOUBLING", "false").strip().lower() == "true"


def chain_mode_x2(cfg: "Config") -> bool:
    """True, если для символа включён экспериментальный chain_mode="fee_addon_x2"."""
    return str(getattr(cfg, "chain_mode", "off") or "off").strip().lower() == "fee_addon_x2"


# Номер ноги, с которой включается x2-формула. Нумерация ног: 1-я — обычный
# вход, 2-я — первый reverse (reverse_chain_step=1), … 5-я — reverse_chain_step=4.
# Значит, в order_manager step — это reverse_chain_step НОВОЙ ноги, и порог 4
# соответствует именно 5-й ноге. Ноги 1–4 идут по обычной логике TP/SL/сайзинга.
X2_MIN_STEP = 4


def chain_step_is_x2(cfg: "Config", step: Optional[int]) -> bool:
    """Включена ли x2-формула для данной reverse-ноги (только с 5-й ноги)."""
    try:
        n = int(step or 0)
    except (TypeError, ValueError):
        n = 0
    return chain_mode_x2(cfg) and n >= X2_MIN_STEP


# --------------------------------------------------------------------------- #
#  Волатильностный гейт для x2.
# --------------------------------------------------------------------------- #
# x2 удваивает ПОЗИЦИЮ на каждой следующей ноге, а SL в fee_addon_x2
# фиксирован (cfg.sl_pct, обычно 0.5%). Если ATR символа сопоставим с этим
# SL, стоп стоит «в шуме»: нога получает стоп за стопом, а удвоение
# превращает серию мелких убытков в один крупный (ZEC #67693: 10 ног,
# 9 стопов по 0.5%, итог -9.5$ при депозите ~31$).
# Гейт разрешает x2 только когда SL не меньше X2_MAX_ATR_MULT ATR рабочего
# таймфрейма, т.е. стоп стоит дальше рыночного шума. 0 — гейт выключен.
# Значение читается из env на каждой ноге, поэтому меняется без рестарта
# контейнера (env процесса) — но для live нужен рестарт процесса бота.
X2_MAX_ATR_MULT_DEFAULT = 2.0


def x2_max_atr_mult() -> float:
    """SL/ATR-порог для x2 (env X2_MAX_ATR_MULT, 0 = гейт выключен)."""
    raw = (os.getenv("X2_MAX_ATR_MULT", "") or "").strip()
    if not raw:
        return X2_MAX_ATR_MULT_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return X2_MAX_ATR_MULT_DEFAULT
    return max(0.0, value)


def reset_chain_mode_after_cycle(cfg: "Config", config_path: str) -> bool:
    """Сбрасывает chain_mode в off после полного закрытия цикла.

    Вызывается ботом, когда позиция стала флэт (любое закрытие цикла: TP,
    cum-loss cap, принудительное закрытие). Если x2 был включён — возвращаем
    обычный режим и пишем это в YAML, чтобы после рестарта x2 не включился снова.
    Возвращает True, если сброс реально произошёл.
    """
    if not chain_mode_x2(cfg):
        return False
    try:
        cfg.chain_mode = "off"
    except Exception:
        pass
    if config_path:
        try:
            update_yaml_config_path(config_path, {"chain_mode": "off"})
        except Exception:
            pass
    return True


def _global_chain_legs_file() -> str:
    """Путь к файлу глобального override max_chain_legs (отдельный для live/testnet)."""
    raw = (os.getenv("MAX_CHAIN_LEGS_FILE") or "").strip()
    if raw:
        return raw
    bot_env = (os.getenv("BOT_ENV") or "").strip().lower()
    if bot_env == "testnet":
        return "/app/data/max_chain_legs_testnet.json"
    return "/app/data/max_chain_legs.json"


def max_chain_legs(cfg: "Config") -> int:
    """Максимальная глубина reverse-цепочки в НОГАХ, включая исходную.

    4 = исходная нога + до 3 разворотов (значение по умолчанию).
    1 = только исходная нога, реверсов нет. <= 0 = без лимита.
    Приоритет:
      1. Env MAX_CHAIN_LEGS (требует перезапуска контейнера);
      2. Глобальный файл max_chain_legs.json (меняется без перезапуска ботов);
      3. Значение из config_<symbol>.yaml / БД (per-bot).
    """
    # 1. Env var (highest priority, requires container restart).
    raw = (os.getenv("MAX_CHAIN_LEGS") or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass

    # 2. Глобальный override-файл: применяется ко ВСЕМ ботам сразу,
    #    боты подхватят новое значение при следующем вызове chain_max_steps()
    #    — без перезапуска Python-процесса. Отдельный файл для live/testnet.
    #    ВАЖНО: 0 — валидное значение («без лимита»), отсутствие override —
    #    это отсутствие файла (его удаляет API при сбросе).
    global_file = _global_chain_legs_file()
    try:
        if os.path.exists(global_file):
            import json
            with open(global_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("max_chain_legs") is not None:
                return int(data["max_chain_legs"])
    except Exception:
        pass

    # 3. Per-bot значение из конфига / БД.
    try:
        return int(getattr(cfg, "max_chain_legs", 4))
    except (TypeError, ValueError):
        return 4


def chain_max_steps(cfg: "Config") -> int:
    """Максимум ШАГОВ reverse-цепочки (реверсов после исходной ноги).

    chain_step позиции = сколько разворотов уже сделано (исходная нога = 0).
    Лимит в ногах max_chain_legs даёт шагов = legs - 1:
      4 ноги -> 3 шага (открываем, пока chain_step < 3);
      1 нога -> 0 шагов (валидный лимит: реверс не открывается никогда).
    -1 = лимита нет (max_chain_legs <= 0). В main.py условия:
      открыть следующую ногу: chain_max < 0 or chain_step < chain_max;
      лимит достигнут:        chain_max >= 0 and chain_step >= chain_max.
    Старые ключи reverse_chain_max / chain_max_depth игнорируются.
    """
    legs = max_chain_legs(cfg)
    if legs <= 0:
        return -1
    return max(legs - 1, 0)


def reverse_w_pct_for_step(cfg: "Config", step: int) -> float:
    """Цель обратной ноги в % (breakeven target).

    Если включён REVERSE_STEP_DOUBLING (testnet): шаги 0 и 1 — базовый
    reverse_breakeven_pct; начиная с 3-го (step>=2) цель удваивается каждый шаг:
    0.5, 0.5, 1, 2, 4, 8 … Иначе — всегда базовое значение (live без изменений).
    """
    base = float(getattr(cfg, "reverse_breakeven_pct", 0.5) or 0.0)
    if not _reverse_step_doubling():
        return base
    s = int(step or 0)
    return base if s <= 1 else base * (2 ** (s - 1))


def reverse_sl_pct_for_step(cfg: "Config", step: int) -> float:
    """Виртуальный SL обратной ноги в % .

    fee_addon_x2: SL первой и всех разворотных ног = cfg.sl_pct (0.5%).
    При REVERSE_STEP_DOUBLING (testnet, вариант B): SL = цель + 0.3, чтобы TP
    оставался достижимым (P(TP) ~ 50%+). Иначе — обычный cfg.reverse_sl_pct.
    """
    if chain_mode_x2(cfg):
        return float(getattr(cfg, "sl_pct", 0.5) or 0.0)
    if not _reverse_step_doubling():
        return float(getattr(cfg, "reverse_sl_pct", 1.0) or 0.0)
    return reverse_w_pct_for_step(cfg, step) + 0.3
