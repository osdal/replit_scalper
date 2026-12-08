#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Сервис «Добавить/убавить объём» — мост между дашбордом и процессом бота.

Зачем отдельный сервис, а не правка state-файла снаружи:
уровни (SL/TP/объём) и позиция живут в ПАМЯТИ процесса бота. Внешний скрипт
поменял бы state-файл, но бот продолжил бы работать со старыми значениями и
перезаписал файл на следующей свече. Поэтому команду исполняет сам бот, а
обмен идёт через общий том (bind-mount data/):

    data/scale_cmd/<SYMBOL>.json         — команда (пишет ЭТОТ сервис)
    data/scale_cmd/<SYMBOL>.result.json  — ответ бота (id совпадает с командой)

Эндпоинты (наружу отдаёт Caddy по пути /scale-api/*, за Basic auth сайта):
    POST /preview  {"symbol":"ADAUSDT","add_usdt":5}        — только расчёт добавки
    POST /execute  {"symbol":"ADAUSDT","add_usdt":5}        — реальная операция добавки
    POST /preview  {"symbol":"ADAUSDT","reduce_usdt":10}    — только расчёт убавления
    POST /execute  {"symbol":"ADAUSDT","reduce_usdt":10}    — реальная операция убавления
    GET  /health

Только стандартная библиотека Python — не требует зависимостей и пересборки
контейнеров.
"""

import json
import os
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.getenv("SCALE_BASE_DIR") or "/opt/trading-bot"
CMD_DIR = os.getenv("SCALE_CMD_DIR") or os.path.join(BASE_DIR, "data", "scale_cmd")
HOST = os.getenv("SCALE_HOST") or "127.0.0.1"
PORT = int(os.getenv("SCALE_PORT") or "5200")
MAX_ADD_USDT = float(os.getenv("SCALE_MAX_ADD_USDT") or "1000")
# Сколько ждать ответа бота. Preview — быстрый (2 REST-запроса). Execute
# включает MARKET-ордер, ожидание позиции и постановку TP/backstop.
PREVIEW_TIMEOUT_SEC = float(os.getenv("SCALE_PREVIEW_TIMEOUT_SEC") or "30")
EXECUTE_TIMEOUT_SEC = float(os.getenv("SCALE_EXECUTE_TIMEOUT_SEC") or "120")

SYMBOL_RE = re.compile(r"^[A-Z0-9]{3,20}$")

_locks = {}
_locks_guard = threading.Lock()


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _lock_for(symbol: str) -> threading.Lock:
    """Один символ — одна операция за раз (preview и execute не пересекаются)."""
    with _locks_guard:
        lk = _locks.get(symbol)
        if lk is None:
            lk = threading.Lock()
            _locks[symbol] = lk
        return lk


def _atomic_write(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, allow_nan=False)
    os.replace(tmp, path)


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _send_command(action: str, symbol: str, add_usdt: float, reduce_usdt: float,
                  timeout: float) -> dict:
    os.makedirs(CMD_DIR, exist_ok=True)
    cmd_id = uuid.uuid4().hex
    cmd_path = os.path.join(CMD_DIR, f"{symbol}.json")
    res_path = os.path.join(CMD_DIR, f"{symbol}.result.json")

    # Старый результат не должен быть принят за ответ на новую команду.
    _remove(res_path)

    payload = {
        "id": cmd_id,
        "symbol": symbol,
        "action": action,
        "add_usdt": add_usdt,
        "reduce_usdt": reduce_usdt,
        "ts": int(time.time()),
    }
    _atomic_write(cmd_path, payload)
    _log(f"command written | {symbol} {action} add_usdt={add_usdt} "
         f"reduce_usdt={reduce_usdt} id={cmd_id}")

    deadline = time.time() + timeout
    while time.time() < deadline:
        res = _read_json(res_path)
        if isinstance(res, dict) and str(res.get("id") or "") == cmd_id:
            _remove(res_path)
            _log(f"result received | {symbol} {action} ok={res.get('ok')} id={cmd_id}")
            return res
        time.sleep(0.25)

    # Бот не ответил: убираем свою команду, чтобы она не «выстрелила» позже,
    # когда бот всё-таки запустится.
    stale = _read_json(cmd_path)
    if isinstance(stale, dict) and str(stale.get("id") or "") == cmd_id:
        _remove(cmd_path)
    _log(f"timeout | {symbol} {action} id={cmd_id} ({timeout:.0f}s)")
    return {
        "id": cmd_id,
        "symbol": symbol,
        "action": action,
        "ok": False,
        "error": f"бот не ответил за {timeout:.0f} с (возможно, не запущен)",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ScaleService/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # тише в journald — пишем только свои строки
        return

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/health", "/healthz"):
            self._send(200, {"ok": True, "dir": CMD_DIR, "ts": int(time.time())})
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/preview", "/execute"):
            self._send(404, {"ok": False, "error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0 or length > 65536:
            self._send(400, {"ok": False, "error": "bad content length"})
            return
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"ok": False, "error": "invalid json"})
            return

        symbol = str(data.get("symbol") or "").upper().strip()
        if not SYMBOL_RE.match(symbol):
            self._send(400, {"ok": False, "error": "invalid symbol"})
            return

        try:
            add_usdt = float(data.get("add_usdt") or 0)
        except (TypeError, ValueError):
            self._send(400, {"ok": False, "error": "add_usdt must be a number"})
            return
        try:
            reduce_usdt = float(data.get("reduce_usdt") or 0)
        except (TypeError, ValueError):
            self._send(400, {"ok": False, "error": "reduce_usdt must be a number"})
            return

        # Ровно одно из полей должно быть > 0.
        if reduce_usdt > 0:
            if add_usdt > 0:
                self._send(400, {
                    "ok": False,
                    "error": "укажите только add_usdt или только reduce_usdt, не оба",
                })
                return
            if not (reduce_usdt <= MAX_ADD_USDT):
                self._send(400, {
                    "ok": False,
                    "error": f"reduce_usdt должен быть в диапазоне (0, {MAX_ADD_USDT:g}]",
                })
                return
            action = f"reduce_{path.lstrip('/')}"
            amount_usdt = reduce_usdt
        else:
            if not (add_usdt > 0) or add_usdt > MAX_ADD_USDT:
                self._send(400, {
                    "ok": False,
                    "error": f"add_usdt должен быть в диапазоне (0, {MAX_ADD_USDT:g}]",
                })
                return
            action = path.lstrip("/")
            amount_usdt = add_usdt

        timeout = PREVIEW_TIMEOUT_SEC if action.endswith("preview") else EXECUTE_TIMEOUT_SEC
        try:
            with _lock_for(symbol):
                result = _send_command(action, symbol, add_usdt, reduce_usdt, timeout)
        except Exception as e:  # noqa: BLE001
            _log(f"dispatch error | {symbol} {action}: {e!r}")
            self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            return
        self._send(200, result)


def main() -> None:
    os.makedirs(CMD_DIR, exist_ok=True)
    _log(f"Scale service listening on {HOST}:{PORT} | dir={CMD_DIR}")
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
