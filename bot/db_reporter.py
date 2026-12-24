"""
Отправляет состояние бота в API сервер по HTTP.
"""
import asyncio
import logging
import math
import os
import socket
from typing import Optional

try:
    import aiohttp
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False

API_URL = os.getenv("DASHBOARD_API_URL", "http://localhost:5000/api")


def _clean_nums(obj):
    """Рекурсивно заменяет float NaN/Infinity на None.

    aiohttp сериализует NaN/Inf как 'NaN'/'Infinity' (расширение Python json),
    а Express strict-JSON парсер отвергает такой JSON -> 400 HTML. Индикаторы
    сигнала (rsi/atr/macd/...) могут быть NaN на коротких данных, поэтому
    очищаем перед отправкой."""
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _clean_nums(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_nums(v) for v in obj]
    return obj



class DbReporter:
    def __init__(self, symbol: str, logger: logging.Logger):
        self.symbol = symbol
        self.log = logger
        self._session: Optional["aiohttp.ClientSession"] = None

    async def _get_session(self):
        if not HAS_AIOHTTP:
            return None
        if self._session is None or self._session.closed:
            # trust_env=False + принудительный IPv4: бот ходит на локальный API,
            # прокси и резолв localhost->IPv6 здесь не нужны (источник лишних сбоев).
            connector = aiohttp.TCPConnector(family=socket.AF_INET, ssl=False)
            self._session = aiohttp.ClientSession(connector=connector, trust_env=False)
        return self._session

    async def report_heartbeat(self, price: float) -> None:
        # Защита: не пишем нулевую/отрицательную цену — иначе дашборд покажет
        # ложный unrealized PnL, посчитанный от цены 0.
        if price is None or price <= 0:
            return
        await self._patch({"current_price": price, "is_running": True})

    async def report_alive(self) -> None:
        """Отметка живости без цены (долгий warm-up, ожидание снятия бана).

        `report_heartbeat(0)` ничего не пишет (защита от цены 0), поэтому во
        время старта, пока не получены свечи, `last_heartbeat` в дашборде
        оставался старым — бот выглядел мёртвым, хотя процесс живой и
        ретраил запросы. Любой PATCH в API обновляет `last_heartbeat`.
        """
        await self._patch({"is_running": True})

    async def report_llm_status(self, llm_status_dict: Optional[dict]) -> None:
        """Передаёт состояние LLM-фильтра (провайдеры, ошибки, лимиты) в БД/дашборд."""
        if llm_status_dict is None:
            return
        await self._patch({"llm_status": llm_status_dict})

    async def report_position(self, position_dict: Optional[dict]) -> None:
        await self._patch({"position": position_dict})

    async def report_stopped(self) -> None:
        await self._patch({"is_running": False, "position": None})

    async def report_stop_reason(self, reason: Optional[str]) -> None:
        """Фиксирует причину самоостановки бота (напр. watchdog) для дашборда.

        Сбрасывается API при следующем старте бота.
        """
        await self._patch({"stop_reason": reason})

    async def report_chain_mode(self, mode: str) -> None:
        """Обновляет chain_mode в БД/дашборде (авто-сброс x2 после закрытия цикла)."""
        await self._patch({"chain_mode": mode})

    async def get_bot(self) -> Optional[dict]:
        """Читает состояние бота из API (используется для stop_requested)."""
        session = await self._get_session()
        if session is None:
            return None
        try:
            async with session.get(
                f"{API_URL}/bots/{self.symbol}",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    return None
                return await resp.json()
        except Exception:
            return None

    async def get_global_mode(self) -> Optional[str]:
        """Глобальный режим флота (semi_auto | manual | auto). None при сбое."""
        session = await self._get_session()
        if session is None:
            return None
        try:
            async with session.get(
                f"{API_URL}/mode",
                timeout=aiohttp.ClientTimeout(total=3),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json()
                mode = str(data.get("mode") or "").strip().lower()
                return mode or None
        except Exception:
            return None

    async def claim_manual_order(self) -> Optional[dict]:
        """Атомарно забирает одну pending-заявку ручного входа для символа."""
        session = await self._get_session()
        if session is None:
            return None
        try:
            async with session.post(
                f"{API_URL}/manual-orders/claim",
                json={"symbol": self.symbol, "supports_limit": True},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json()
                order = data.get("order")
                return order if isinstance(order, dict) else None
        except Exception as e:
            self.log.debug(f"[MANUAL] claim error: {e}")
            return None

    async def get_manual_order(self, order_id: int) -> Optional[dict]:
        """Текущее состояние ручной заявки (для проверки cancel_requested)."""
        session = await self._get_session()
        if session is None:
            return None
        try:
            async with session.get(
                f"{API_URL}/manual-orders/{int(order_id)}",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json()
                order = data.get("order")
                return order if isinstance(order, dict) else None
        except Exception as e:
            self.log.debug(f"[MANUAL] get order error: {e}")
            return None

    async def update_manual_order_progress(
        self,
        order_id: int,
        claim_token: str,
        result: Optional[dict] = None,
        note: Optional[str] = None,
    ) -> Optional[dict]:
        """Промежуточный статус claimed-заявки (лимит выставлен на бирже)."""
        session = await self._get_session()
        if session is None:
            return None
        payload = {"claim_token": claim_token}
        if result is not None:
            payload["result"] = _clean_nums(result)
        if note is not None:
            payload["note"] = note
        try:
            async with session.post(
                f"{API_URL}/manual-orders/{int(order_id)}/progress",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json()
                order = data.get("order")
                return order if isinstance(order, dict) else {}
        except Exception as e:
            self.log.debug(f"[MANUAL] progress error: {e}")
            return None

    async def ack_manual_order(
        self,
        order_id: int,
        claim_token: str,
        status: str,
        result: Optional[dict] = None,
        note: Optional[str] = None,
    ) -> bool:
        """Фиксирует итог ручной заявки (done/failed) с токеном захвата."""
        session = await self._get_session()
        if session is None:
            return False
        try:
            async with session.post(
                f"{API_URL}/manual-orders/{int(order_id)}/ack",
                json={
                    "claim_token": claim_token,
                    "status": status,
                    "result": _clean_nums(result) if result is not None else None,
                    "note": note,
                },
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    return False
                data = await resp.json()
                return bool(data.get("updated", True))
        except Exception as e:
            self.log.debug(f"[MANUAL] ack error: {e}")
            return False

    # ---------------- relay signals (testnet -> live) ----------------
    async def publish_relay_signal(self, payload: dict) -> bool:
        """Публикует сигнал в live-API (env SIGNAL_RELAY_URL). Best-effort."""
        base = os.getenv("SIGNAL_RELAY_URL")
        if not base:
            return False
        session = await self._get_session()
        if session is None:
            return False
        try:
            async with session.post(
                f"{base.rstrip('/')}/signals",
                json=_clean_nums(dict(payload)),
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    self.log.warning(f"[RELAY] publish failed: {resp.status}")
                    return False
                return True
        except Exception as e:
            self.log.debug(f"[RELAY] publish error: {e}")
            return False

    async def get_relay_signals(self) -> list:
        session = await self._get_session()
        if session is None:
            return []
        try:
            async with session.get(
                f"{API_URL}/signals?symbol={self.symbol}&limit=20",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    return []
                data = await resp.json()
                return data.get("signals") or []
        except Exception as e:
            self.log.debug(f"[RELAY] fetch error: {e}")
            return []

    async def ack_relay_signal(self, signal_id: int, status: str = "consumed", note: Optional[str] = None) -> None:
        session = await self._get_session()
        if session is None:
            return
        try:
            async with session.post(
                f"{API_URL}/signals/{signal_id}/ack",
                json={"status": status, "note": note},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                return
        except Exception:
            return

    async def report_rejected(self, signal_data: dict, reason: str, qty: float = 0.0, mode: str = "paper") -> Optional[int]:
        """Записывает сигнал, отклонённый риск-контролем, как сделку со статусом 'rejected'.
        Включает все детали как у обычной сделки, только с пометкой причины отклонения.
        Возвращает id созданной записи."""
        import datetime as _dt
        payload = {
            "symbol": self.symbol,
            "direction": signal_data.get("direction", "LONG"),
            "entry_price": signal_data.get("entry_price", 0.0),
            "exit_price": None,
            "sl_price": signal_data.get("sl_price", 0.0),
            "tp1_price": signal_data.get("tp1_price", 0.0),
            "tp2_price": signal_data.get("tp2_price", 0.0),
            "qty": qty,
            "pnl": None,
            "exit_reason": None,
            "entry_time": _dt.datetime.utcnow().isoformat(),
            "exit_time": None,
            "is_open": False,  # Отклонённые позиции не считаются открытыми
            "mode": mode,
            "status": "rejected",
            "reject_reason": reason,
        }
        if signal_data.get("ema_fast") is not None:
            payload["ema_fast"] = signal_data.get("ema_fast")
            payload["ema_slow"] = signal_data.get("ema_slow")
            payload["volume"] = signal_data.get("volume")
            payload["volume_ma"] = signal_data.get("volume_ma")
        payload["preset"] = signal_data.get("preset")
        payload["rsi"] = signal_data.get("rsi")
        payload["macd"] = signal_data.get("macd")
        payload["macd_signal"] = signal_data.get("macd_signal")
        payload["macd_hist"] = signal_data.get("macd_hist")
        payload["bb_upper"] = signal_data.get("bb_upper")
        payload["bb_middle"] = signal_data.get("bb_middle")
        payload["bb_lower"] = signal_data.get("bb_lower")
        payload["atr"] = signal_data.get("atr")
        payload["quote_volume"] = signal_data.get("quote_volume")
        return await self._post_trade(payload)

    async def _post_trade(self, trade: dict) -> Optional[int]:
        for attempt in range(3):
            session = await self._get_session()
            if session is None:
                return None
            try:
                payload = _clean_nums(dict(trade))
                payload.setdefault("symbol", self.symbol)
                payload.setdefault("rsi", trade.get("rsi"))
                payload.setdefault("macd", trade.get("macd"))
                payload.setdefault("macd_signal", trade.get("macd_signal"))
                payload.setdefault("macd_hist", trade.get("macd_hist"))
                payload.setdefault("bb_upper", trade.get("bb_upper"))
                payload.setdefault("bb_middle", trade.get("bb_middle"))
                payload.setdefault("bb_lower", trade.get("bb_lower"))
                payload.setdefault("atr", trade.get("atr"))
                payload.setdefault("preset", trade.get("preset"))
                async with session.post(
                    f"{API_URL}/trades",
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status in (200, 201):
                        data = await resp.json()
                        return data.get("id")
                    body = ""
                    try:
                        body = await resp.text()
                    except Exception:
                        pass
                    self.log.warning(f"[REPORTER] rejected trade POST failed: {resp.status} body={body[:300]} url={API_URL}/trades")
                    # Не сдаёмся сразу на не-2xx — сервер под нагрузкой может
                    # временно отвечать ошибкой. Повторяем в рамках цикла попыток.
                    if attempt < 2:
                        await asyncio.sleep(0.5)
                        continue
                    return None
            except Exception as e:
                self.log.warning(f"[REPORTER] rejected trade attempt {attempt+1} error: {type(e).__name__}: {e} url={API_URL}/trades")
                await self._close_session()
                if attempt < 2:
                    await asyncio.sleep(0.5)
        return None

    async def report_trade(self, trade: dict) -> Optional[int]:
        """Записывает новую сделку. Возвращает ID созданной записи."""
        for attempt in range(3):
            session = await self._get_session()
            if session is None:
                return None
            try:
                payload = _clean_nums(dict(trade))
                payload.setdefault("rsi", trade.get("rsi"))
                payload.setdefault("macd", trade.get("macd"))
                payload.setdefault("macd_signal", trade.get("macd_signal"))
                payload.setdefault("macd_hist", trade.get("macd_hist"))
                payload.setdefault("bb_upper", trade.get("bb_upper"))
                payload.setdefault("bb_middle", trade.get("bb_middle"))
                payload.setdefault("bb_lower", trade.get("bb_lower"))
                payload.setdefault("atr", trade.get("atr"))
                payload.setdefault("preset", trade.get("preset"))
                async with session.post(
                    f"{API_URL}/trades",
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status in (200, 201):
                        data = await resp.json()
                        return data.get("id")
                    else:
                        self.log.debug(f"[REPORTER] trade POST failed: {resp.status}")
                        return None
            except Exception as e:
                self.log.debug(f"[REPORTER] trade attempt {attempt+1} error: {e}")
                await self._close_session()
                if attempt < 2:
                    await asyncio.sleep(0.5)
        return None

    async def patch_trade(self, trade_id: int, data: dict) -> bool:
        """Обновляет существующую сделку (закрытие). Возвращает True если успешно."""
        data = _clean_nums(dict(data))
        for attempt in range(3):
            session = await self._get_session()
            if session is None:
                return False
            try:
                async with session.patch(
                    f"{API_URL}/trades/{trade_id}",
                    json=data,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status >= 400:
                        body = ""
                        try:
                            body = await resp.text()
                        except Exception:
                            pass
                        self.log.warning(f"[REPORTER] trade PATCH failed: {resp.status} body={body[:200]} id={trade_id} url={API_URL}/trades/{trade_id}")
                        return False
                    return True
            except Exception as e:
                self.log.warning(f"[REPORTER] patch_trade attempt {attempt+1} error: {type(e).__name__}: {e} id={trade_id}")
                await self._close_session()
                if attempt < 2:
                    await asyncio.sleep(0.5)
        return False

    async def get_trade(self, trade_id: int) -> Optional[dict]:
        """Возвращает сделку по id из БД (для получения entry_time восстановленных позиций)."""
        for attempt in range(3):
            session = await self._get_session()
            if session is None:
                return None
            try:
                async with session.get(
                    f"{API_URL}/trades/{trade_id}",
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    return None
            except Exception as e:
                self.log.debug(f"[REPORTER] get_trade attempt {attempt+1} error: {e}")
                await self._close_session()
                if attempt < 2:
                    await asyncio.sleep(0.5)
        return None

    async def get_pending_rejected_trades(self) -> list[dict]:
        """Возвращает все отклонённые сделки без exit_reason (ожидают симуляции)."""
        session = await self._get_session()
        if not session:
            return []
        try:
            async with session.get(
                f"{API_URL}/trades",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return [
                        t for t in data.get("trades", [])
                        if t.get("status") == "rejected" and not t.get("exit_reason")
                        and not str(t.get("reject_reason") or "").startswith("skip:")
                    ]
        except Exception as e:
            self.log.debug(f"[REPORTER] get_pending_rejected_trades error: {e}")
        return []

    async def _patch(self, data: dict) -> None:
        # Retry across API restarts: on a connection error, rebuild the
        # session (the old one holds a dead connection after the server
        # restarts) and try again a few times.
        for attempt in range(3):
            session = await self._get_session()
            if session is None:
                return
            try:
                async with session.patch(
                    f"{API_URL}/bots/{self.symbol}",
                    json=_clean_nums(dict(data)),
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status >= 400:
                        self.log.warning(f"[REPORTER] bot PATCH failed: {resp.status} url={API_URL}/bots/{self.symbol}")
                    return
            except Exception as e:
                self.log.debug(f"[REPORTER] PATCH attempt {attempt+1} error: {e}")
                # Session likely stale after an API restart — drop and rebuild it.
                await self._close_session()
                if attempt < 2:
                    await asyncio.sleep(0.5)

    async def _close_session(self) -> None:
        if self._session and not self._session.closed:
            try:
                await self._session.close()
            except Exception:
                pass
        self._session = None

    async def close(self) -> None:
        await self._close_session()
