#!/usr/bin/env python3
"""Read-only HTTP-сервис для страницы «Контроль» (ops/ops_snapshot.py).

Зачем отдельный сервис, а не маршруты api-server: live-контейнер запускает
``tsx src/index.ts`` без watch, поэтому новый маршрут в api-server потребовал
бы рестарта ``replit_scalper-api-live`` — а это трогает ботов. Здесь отдельный
процесс на 127.0.0.1, который только читает файлы и SQLite (``mode=ro``).

Endpoints (только GET):
  /ops/summary   снапшот из ops_snapshot.build_snapshot (кеш OPS_CACHE_TTL_SEC)
  /ops/healthz   {"ok": true}

Запуск:
  python3 -m ops.ops_server                # 127.0.0.1:5013
  OPS_PORT=5013 OPS_ROOT=/opt/trading-bot python3 -m ops.ops_server
"""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from .ops_snapshot import build_snapshot

HOST = os.getenv("OPS_HOST", "127.0.0.1")
PORT = int(os.getenv("OPS_PORT", "5013") or 5013)
ROOT = os.getenv("OPS_ROOT", "/opt/trading-bot")
CACHE_TTL_SEC = float(os.getenv("OPS_CACHE_TTL_SEC", "10") or 10)


class SnapshotCache:
    """Один снапшот на TTL: несколько вкладок не плодят чтение БД."""

    def __init__(self, root: str = ROOT, ttl: float = CACHE_TTL_SEC) -> None:
        self.root = root
        self.ttl = ttl
        self._lock = threading.Lock()
        self._at = 0.0
        self._snap: Optional[dict] = None

    def get(self, now: Optional[float] = None) -> Tuple[dict, float]:
        current = time.time() if now is None else float(now)
        with self._lock:
            if self._snap is None or current - self._at >= self.ttl:
                snap = build_snapshot(self.root, current)
                self._at = current
                self._snap = snap
            else:
                snap = dict(self._snap)
            snap = dict(snap)
            snap["cache_age_sec"] = round(current - self._at, 1)
            return snap, current - self._at


_CACHE = SnapshotCache()


def make_handler(cache: SnapshotCache):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ops-readonly/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # меньше шума в логах
            return

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path in ("/ops/healthz", "/healthz"):
                self._send(200, {"ok": True})
                return
            if path in ("/ops/summary", "/ops", "/summary"):
                try:
                    snap, age = cache.get()
                except Exception as exc:  # сервис не должен падать от битого файла
                    self._send(503, {"error": f"snapshot failed: {exc}"})
                    return
                snap["cache_age_sec"] = round(age, 1)
                self._send(200, snap)
                return
            self._send(404, {"error": "not found", "paths": ["/ops/summary", "/ops/healthz"]})

        def do_POST(self) -> None:  # noqa: N802
            self._send(405, {"error": "read-only service"})

        do_PUT = do_POST
        do_DELETE = do_POST
        do_PATCH = do_POST

    return Handler


def create_server(host: str = HOST, port: int = PORT, root: str = ROOT,
                  ttl: float = CACHE_TTL_SEC) -> ThreadingHTTPServer:
    cache = SnapshotCache(root, ttl)
    server = ThreadingHTTPServer((host, port), make_handler(cache))
    server.daemon_threads = True
    return server


def main() -> int:
    server = create_server()
    print(f"ops read-only service on http://{HOST}:{PORT} root={ROOT} ttl={CACHE_TTL_SEC}s",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
