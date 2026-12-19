"""Cumulative loss cap для reverse-цепочки.

Суммарный результат цикла = реализованный net всех закрытых ног (с комиссиями)
+ текущий unrealized открытой позиции. Как только суммарный УБЫТОК достигает
``pct``% от депозита цикла — цикл должен быть закрыт немедленно (не дожидаясь
закрытия ноги).

Пример (депозит $40, 5% = $2.00):
    ноги: -0.1, -0.3, -1.0  → realized = -1.4
    4-я нога плавает на -0.6 → total = -2.0 → cap сработал.

Ключевые решения:
* База порога — ТЕКУЩИЙ баланс счёта (wallet), пересчитывается на каждой
  проверке, а не фиксируется на старте цепочки. По мере убытков база сжимается
  вместе с реальным остатком денег: лимит в USD уменьшается пропорционально
  тому, сколько на счёте СЕЙЧАС, а не сколько было при открытии позиции
  (CUM_CAP_REF_MODE=current, по умолчанию).
* Режим fixed (CUM_CAP_REF_MODE=fixed) возвращает старое поведение: депозит
  фиксируется ОДИН раз на цикл и не пересчитывается до полного флэта.
* Результат считается со знаком: прибыльная нога/плавающий плюс компенсируют
  убыток (как в формулировке «-0.1 -0.3 -1.0 ...»), а не обнуляются.
* Любой сбой получения данных НЕ трактуется как «убытка нет»: проверка
  пропускается и сбой логируется (не чаще раза в ``warn_interval_sec``).
* Модуль не импортирует ни binance, ни pandas — тестируется на заглушках.
"""
from __future__ import annotations

import os
import time
import zlib
from dataclasses import dataclass
from typing import Callable, Optional

EPS = 1e-9

# Нижняя граница интервала периодической проверки (сек). Каждая проверка — это
# REST positionRisk (weight 5) на КАЖДОГО бота в reverse-цепочке; при 1 с это
# 300 weight/мин на бота, а лимит Binance Futures — общий на IP (2400/мин на все
# процессы). Переопределяется переменной CUM_CAP_MIN_INTERVAL_SEC.
MIN_INTERVAL_SEC = float(os.getenv("CUM_CAP_MIN_INTERVAL_SEC") or "10")


@dataclass
class CapSnapshot:
    realized_pnl: float      # net реализованный результат цикла (<0 — убыток)
    unrealized_pnl: float    # плавающий результат открытой позиции (<0 — убыток)
    ref: float               # депозит цикла, от которого считается порог
    pct: float               # лимит, % от депозита
    threshold: float         # ref * pct / 100 (в USD)
    # True — снимок сделан по жёсткому дедлайну «протухшей» позиции
    # (EXPIRED_HARD_CLOSE_HOURS), т.е. цикл закрывается принудительно даже
    # в минусе, а не потому что достигнут минимальный плюс/cum-loss cap.
    deadline: bool = False
    # Единственный порог — ref*pct/100 от глобального max_position_loss_pct
    # (поле usd_cap оставлено для совместимости и всегда 0).
    usd_cap: float = 0.0

    @property
    def total_pnl(self) -> float:
        return self.realized_pnl + self.unrealized_pnl

    @property
    def cum_loss(self) -> float:
        """Суммарный убыток цикла в USD (>0 — убыток, <=0 — цикл в плюсе)."""
        return -self.total_pnl

    @property
    def hit(self) -> bool:
        return self.threshold > 0 and self.cum_loss + EPS >= self.threshold

    def describe(self) -> str:
        if self.usd_cap > 0:
            basis = f"${self.usd_cap:.2f} per-symbol"
        else:
            basis = f"{self.pct}% of {self.ref:.2f}"
        return (
            f"cum_loss={self.cum_loss:.4f} threshold={self.threshold:.4f} "
            f"({basis}) "
            f"realized={self.realized_pnl:+.4f} unrealized={self.unrealized_pnl:+.4f}"
        )


class CumLossCap:
    def __init__(
        self,
        pct: float,
        fixed_ref_usd: float = 0.0,
        interval_sec: float = 1.0,
        min_interval_sec: Optional[float] = None,
        realized_ttl_sec: float = 30.0,
        realized_ttl_jitter: float = 0.0,
        realized_stale_max_sec: float = 900.0,
        balance_stale_max_sec: float = 3600.0,
        warn_interval_sec: float = 60.0,
        usd_cap: float = 0.0,
        ref_mode: Optional[str] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.pct = float(pct or 0.0)
        self.usd_cap = float(usd_cap or 0.0)
        self.fixed_ref_usd = float(fixed_ref_usd or 0.0)
        # База порога: "current" — текущий баланс на каждой проверке (по
        # умолчанию), "fixed" — снимок на старте цепочки (старое поведение).
        mode = (ref_mode if ref_mode is not None
                else (os.getenv("CUM_CAP_REF_MODE") or "current"))
        mode = str(mode).strip().lower()
        self.ref_mode = mode if mode in ("current", "fixed") else "current"
        floor = MIN_INTERVAL_SEC if min_interval_sec is None else float(min_interval_sec)
        self.interval_sec = max(float(interval_sec), floor)
        self.realized_ttl_sec = float(realized_ttl_sec)
        # Разброс TTL по символу (0..0.9). Без него десятки ботов с одинаковым
        # TTL обновляют realized-net синхронно и дают залп userTrades в общий
        # IP-лимит Binance (2400 weight/min на все процессы).
        self.realized_ttl_jitter = min(max(float(realized_ttl_jitter), 0.0), 0.9)
        # Сколько секунд допустимо использовать последний известный net, когда
        # биржевые филлы недоступны (rate-limit/бан). Иначе cap молча отключится.
        self.realized_stale_max_sec = max(float(realized_stale_max_sec), 0.0)
        # Сколько секунд допустимо использовать последний известный баланс,
        # когда get_balance упал/вернул 0 (напр. -429 во время движения).
        self.balance_stale_max_sec = max(float(balance_stale_max_sec), 0.0)
        self.warn_interval_sec = float(warn_interval_sec)
        self._clock = clock
        self._ref: dict[str, float] = {}           # fixed deposit per symbol (set once per chain)
        self._ts: dict[str, float] = {}
        self._realized: dict[str, tuple[int, float, float]] = {}  # step, ts, net
        # Последний известный положительный баланс (fallback при сбое/0).
        # Не сбрасывается в reset(): это свойство счёта, а не цикла.
        self._last_ref: dict[str, float] = {}
        self._last_ref_ts: dict[str, float] = {}
        self._warn_ts: dict[str, float] = {}
        self._initialized: dict[str, bool] = {}    # whether deposit was fixed for this symbol
        self._in_reverse_chain: dict[str, bool] = {}  # whether reverse chain is active

    @property
    def enabled(self) -> bool:
        return self.pct > 0 or self.usd_cap > 0

    def reset(self, symbol: str) -> None:
        """Полный сброс состояния цикла для символа (после полного флэта цепочки)."""
        self._ref.pop(symbol, None)
        self._initialized.pop(symbol, None)
        self._in_reverse_chain.pop(symbol, None)
        self._realized.pop(symbol, None)
        self._ts.pop(symbol, None)
        self._warn_ts.pop(symbol, None)


    def mark_chain_ended(self, symbol: str) -> None:
        """Отметить, что реверс-цепочка полностью завершена (флэт).
        Вызывать ТОЛЬКО когда позиция полностью закрыта и больше нет реверс-ног.
        """
        self._in_reverse_chain.pop(symbol, None)
        # НЕ сбрасываем _initialized и _ref здесь - reset() вызывается отдельно
        # при полном флэте.

    def is_in_chain(self, symbol: str) -> bool:
        """Проверка, активна ли реверс-цепочка для символа."""
        return self._in_reverse_chain.get(symbol, False)

    def _warn(
        self,
        symbol: str,
        log,
        msg: str,
        *,
        prefix: str = "cum-loss cap check skipped",
    ) -> None:
        now = self._clock()
        if now - self._warn_ts.get(symbol, -1e18) < self.warn_interval_sec:
            return
        self._warn_ts[symbol] = now
        log.warning(f"[REVERSE] {prefix} | symbol={symbol} {msg}")

    def _realized_ttl_for(self, symbol: str) -> float:
        """TTL кэша реализованного net с разбросом по символу.

        crc32, а не hash(): hash() рандомизирован per-process (PYTHONHASHSEED),
        а разброс должен быть стабильным между рестартами и процессами.
        """
        ttl = self.realized_ttl_sec
        if self.realized_ttl_jitter <= 0 or ttl <= 0:
            return ttl
        bucket = (zlib.crc32(symbol.encode("utf-8")) % 1000) / 999.0  # 0..1
        return ttl * (
            1.0 - self.realized_ttl_jitter
            + 2.0 * self.realized_ttl_jitter * bucket
        )

    async def evaluate(
        self,
        symbol: str,
        order_mgr,
        tracker,
        log,
        *,
        fresh: bool = False,
        net_realized: Optional[float] = None,
        unrealized: Optional[float] = None,
    ) -> Optional[CapSnapshot]:
        """Считает снимок цикла. None — данных недостаточно (сбой запроса).

        fresh        — не использовать кэш реализованного (после закрытия ноги).
        net_realized — уже известный net цикла (если caller его только что считал).
        unrealized   — уже известный unrealized книги (если caller его только что взял).
        """
        pos = tracker.position
        step = int(getattr(pos, "reverse_chain_step", 0) or 0) if pos is not None else 0
        now = self._clock()
        is_reverse = bool(getattr(pos, "is_reverse", False)) if pos is not None else False

        # Помечаем, что реверс-цепочка активна, если есть реверс-позиция
        if is_reverse:
            self._in_reverse_chain[symbol] = True

        # --- реализованный net цикла ---------------------------------------
        stale_used = False
        synthetic_single = False
        if not is_reverse and net_realized is None:
            # Одиночная позиция (первая нога цикла): закрытых ног ещё нет,
            # суммировать нечего — считаем только плавающий результат. Так
            # лимит работает и для обычного (не reverse) входа.
            net_realized = 0.0
            synthetic_single = True
        if net_realized is None:
            cached = self._realized.get(symbol)
            if (not fresh and cached is not None and cached[0] == step
                    and now - cached[1] < self._realized_ttl_for(symbol)):
                net_realized = cached[2]
            else:
                failed = False
                try:
                    net_realized, _, _ = await tracker.cycle_realized_net()
                except Exception as e:  # noqa: BLE001
                    self._warn(symbol, log, f"realized unavailable: {e!r}")
                    failed = True
                if failed or net_realized is None:
                    # FAIL-SAFE: сбой биржевых филлов (rate-limit/бан) не должен
                    # полностью отключать cum-loss cap. Берём последний net ТОГО
                    # ЖЕ шага, если он не старше realized_stale_max_sec: слегка
                    # устаревший реальный net лучше, чем незащищённый цикл.
                    stale = self._realized.get(symbol)
                    if (stale is not None and stale[0] == step
                            and now - stale[1] <= self.realized_stale_max_sec):
                        net_realized = stale[2]
                        stale_used = True
                        self._warn(
                            symbol, log,
                            f"realized unavailable — using stale net "
                            f"{net_realized:+.4f} age={now - stale[1]:.0f}s",
                            prefix="cum-loss cap degraded (stale net)",
                        )
                    else:
                        self._warn(symbol, log, "realized unavailable (exchange fills)")
                        return None
        net_realized = float(net_realized)
        # «Протухшее» значение не продлеваем: иначе оно навсегда останется
        # «свежим» и cap застрянет на устаревшем net. Для одиночной позиции
        # (0.0 синтетический) кэш не пишем: когда откроется reverse-нога,
        # step ещё может быть 0, и закэшированный 0.0 занизил бы убыток цикла.
        if not stale_used and not synthetic_single:
            self._realized[symbol] = (step, now, net_realized)

        # --- плавающий результат -------------------------------------------
        if unrealized is None:
            try:
                unrealized = await order_mgr.get_unrealized_pnl(fresh=fresh)
            except Exception as e:  # noqa: BLE001
                self._warn(symbol, log, f"unrealized unavailable: {e!r}")
                return None
            if unrealized is None:
                self._warn(symbol, log, "unrealized unavailable (position fetch failed)")
                return None
        unrealized = float(unrealized)

        # --- база порога (депозит цикла) -----------------------------------
        # fixed_ref_usd > 0 — жёсткое переопределение (env/тесты), не зависит
        # от режима и не трогает баланс.
        # "current" (по умолчанию) — берём ТЕКУЩИЙ баланс счёта на каждой
        #   проверке: порог всегда считается от того, сколько денег на счёте
        #   СЕЙЧАС, а не на момент открытия цепочки.
        # "fixed" — старое поведение: снимок один раз на старте цепочки.
        if self.fixed_ref_usd > 0:
            ref = self.fixed_ref_usd
            self._in_reverse_chain[symbol] = True
        elif self.ref_mode == "current":
            # При сбое/0 баланса (напр. -429 gate blocked во время резкого
            # движения) не пропускаем проверку: берём последний известный
            # положительный баланс, если он не старше balance_stale_max_sec.
            try:
                ref = float(await order_mgr.get_balance("live", force=False))
                _bal_err = f"balance invalid: {ref}" if ref <= 0 else ""
            except Exception as e:  # noqa: BLE001
                ref = 0.0
                _bal_err = f"balance unavailable: {e!r}"
            if ref > 0:
                self._last_ref[symbol] = ref
                self._last_ref_ts[symbol] = now
            else:
                cached = self._last_ref.get(symbol, 0.0)
                age = now - self._last_ref_ts.get(symbol, -1e18)
                if cached > 0 and age <= self.balance_stale_max_sec:
                    self._warn(
                        symbol, log,
                        f"{_bal_err}; using last known balance {cached:.2f} "
                        f"(age {int(age)}s, ttl {int(self.balance_stale_max_sec)}s)",
                        prefix="cum-loss cap balance fallback",
                    )
                    ref = cached
                else:
                    self._warn(symbol, log, _bal_err)
                    return None
            self._in_reverse_chain[symbol] = True
        else:
            # "fixed": снимок один раз на старте цепочки и не пересчитываем.
            if not self._initialized.get(symbol, False):
                ref = self._ref.get(symbol, 0.0)
                if ref <= 0:
                    try:
                        wallet = float(await order_mgr.get_balance("live", force=True))
                    except Exception as e:  # noqa: BLE001
                        self._warn(symbol, log, f"balance unavailable: {e!r}")
                        return None
                    if wallet <= 0:
                        self._warn(symbol, log, f"balance invalid: {wallet}")
                        return None
                    # wallet сейчас = депозит на старте цикла + net реализованного
                    ref = wallet - net_realized
                    if ref <= 0:
                        ref = wallet
                    self._ref[symbol] = ref
                self._initialized[symbol] = True
                self._in_reverse_chain[symbol] = True
            else:
                ref = self._ref.get(symbol, 0.0) or self.fixed_ref_usd

        return CapSnapshot(
            realized_pnl=net_realized,
            unrealized_pnl=unrealized,
            ref=ref,
            pct=self.pct,
            threshold=(self.usd_cap if self.usd_cap > 0
                       else ref * self.pct / 100.0),
            usd_cap=self.usd_cap,
        )

    async def should_close(
        self, symbol: str, order_mgr, tracker, log
    ) -> Optional[CapSnapshot]:
        """Периодическая проверка (не чаще interval_sec).

        Возвращает снимок, если лимит достигнут и цикл надо закрыть, иначе None.
        """
        if not self.enabled:
            return None
        pos = tracker.position
        if not tracker.has_open_position() or pos is None:
            # Нет открытой позиции (первая нога или реверс) - цепочка могла закончиться
            if self._in_reverse_chain.get(symbol, False):
                # Цепочка была активна, но теперь позиции нет - цепочка закончилась
                self._in_reverse_chain.pop(symbol, None)
                self.reset(symbol)
            return None
        now = self._clock()
        if now - self._ts.get(symbol, -1e18) < self.interval_sec:
            return None
        self._ts[symbol] = now
        snap = await self.evaluate(symbol, order_mgr, tracker, log)
        if snap is not None and snap.hit:
            return snap
        return None