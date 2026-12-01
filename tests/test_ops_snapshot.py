#!/usr/bin/env python3
"""Тесты read-only ops-снапшота и сервиса на синтетических файлах.

Запуск из корня проекта:

    python3 -m unittest discover -s tests -v

Никаких обращений к сети и к /opt/trading-bot: всё во временном каталоге,
именно это и проверяем — снапшот строится только из файлов.
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

ROOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT_DIR)

from ops import ops_snapshot as S  # noqa: E402
from ops import ops_server as SRV  # noqa: E402


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def write(root: str, rel: str, text: str) -> str:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def write_json(root: str, rel: str, payload) -> str:
    return write(root, rel, json.dumps(payload))


def make_db(root: str, now: float, stale: bool = False) -> None:
    path = os.path.join(root, "data", "bot_live.db")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE bots (symbol TEXT, is_running INTEGER, last_heartbeat TEXT,"
            " current_price REAL, position TEXT, armed INTEGER, mode TEXT)"
        )
        con.execute(
            "CREATE TABLE trades (id INTEGER PRIMARY KEY, symbol TEXT,"
            " entry_time TEXT, is_open INTEGER)"
        )
        hb = iso(now - 10 if not stale else now - 900)
        con.execute(
            "INSERT INTO bots VALUES (?,?,?,?,?,?,?)",
            ("WIFUSDT", 1, hb, 0.15, json.dumps({"remaining_qty": 10}), 1, "auto"),
        )
        con.execute(
            "INSERT INTO trades (symbol, entry_time, is_open) VALUES (?,?,1)",
            ("WIFUSDT", iso(now - 7200)),
        )
        con.commit()
    finally:
        con.close()


def make_fixture(root: str, now: float, *, stale_bot: bool = False,
                 net_last: float = 3.0, dpnl_last: float = 0.15,
                 gate_weight: int = 1300, ban_active: bool = False,
                 quant_locked: bool = False, quant_recover_in: float = 3600,
                 chain_debt: float = -2.5, chain_depth_step: int = 5,
                 wallet_usd: float = 100.0) -> None:
    make_db(root, now, stale=stale_bot)

    # gate-файлы: один свежий, один протухший (протухший не должен влиять).
    write_json(root, "bot/data/binance_gate_live.json.1", {
        "ts": now - 2, "used_weight_1m": gate_weight,
        "ban_until_ms": int((now + 60) * 1000) if ban_active else 0,
    })
    write_json(root, "bot/data/binance_gate_live.json.2", {
        "ts": now - 3600, "used_weight_1m": 2400, "ban_until_ms": 0,
    })

    # state + income: цепочка с заданными глубиной и долгом (по умолчанию depth 6, -2.5).
    write_json(root, "bot/state_live_wifusdt.json", {
        "direction": "LONG", "entry_price": 0.14, "remaining_qty": 10,
        "is_reverse": True, "reverse_chain_step": chain_depth_step, "opened_at": iso(now - 600),
    })
    write_json(root, "data/chain_debt_income_live.json", {
        "covered_from": int((now - 86400) * 1000),
        "covered_to": int(now * 1000),
        "rows": [{
            "symbol": "WIFUSDT", "incomeType": "REALIZED_PNL",
            "income": str(chain_debt), "time": int((now - 3600) * 1000),
        }],
    })
    write(root, "data/chain_debt_live.csv",
          "ts_utc,chains,chains_depth_ge4,sum_notional_usd,wallet_usd\n"
          f"{iso(now - 60)},1,1,1.4,{wallet_usd}\n")

    quant_header = "time,symbol,indicator,value,triggerValue,isLocked,plannedRecoverTime\n"
    if quant_locked:
        recover_ms = int((now + quant_recover_in) * 1000)
        raw = (
            "[{'isLocked': True, 'indicator': 'UFR', 'value': 1.0,"
            " 'triggerValue': 0.99, 'plannedRecoverTime': %d},"
            " {'isLocked': True, 'indicator': 'DR', 'value': 1.0,"
            " 'triggerValue': 0.9, 'plannedRecoverTime': %d}]" % (recover_ms, recover_ms)
        )
        quant_row = f'{iso(now - 60)},ACCOUNT,SOLUSDT,"{raw}",,,\n'
    else:
        quant_row = f"{iso(now - 60)},none,none,none,,,\n"
    write(root, "data/quant_status_live.csv", quant_header + quant_row)
    write(root, "data/daily_exchange_pnl.csv",
          "date,realized,commission,funding,transfer,net,wallet\n"
          f"2026-11-30,-1.0,-0.5,0.0,0.0,-{abs(net_last)},0.0\n"
          f"2026-12-01,{net_last},0.0,0.0,0.0,{net_last},0.0\n")
    write(root, "data/binance_ban_events_live.log",
          f"{iso(now - 86400)} BAN until={int((now - 86300) * 1000)} weight=2390/2400 bots=50\n")
    write(root, "bot/logs/events.log",
          "\n".join([
              f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 30))} [WIFUSDT] SL_HIT | price=0.14 qty=10.0 tp1_hit=False",
              f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 20))} [WIFUSDT] REVERSE_CHAIN_STOP | reason=cum-loss",
              f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 10))} [WIFUSDT] POSITION_OPEN | LONG entry=0.14 qty=10.0",
              "мусорная строка без формата",
              "",
          ]))


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.now = 1_796_000_000.0
        make_fixture(self.root, self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_weight_from_fresh_gate_only(self):
        snap = S.build_snapshot(self.root, self.now)
        w = snap["health"]["weight"]
        self.assertEqual(w["used"], 1300)          # протухший 2400 не учитывается
        self.assertEqual(w["fresh_files"], 1)
        self.assertEqual(w["stale_files"], 1)
        self.assertEqual(w["status"], "warn")      # 1300/2400 = 54%

    def test_ban_active_is_crit(self):
        make_fixture(self.root, self.now, ban_active=True)
        snap = S.build_snapshot(self.root, self.now)
        self.assertTrue(snap["health"]["ban"]["active"])
        self.assertEqual(snap["health"]["status"], "crit")

    def test_bot_heartbeat_stale(self):
        make_fixture(self.root, self.now, stale_bot=True)
        snap = S.build_snapshot(self.root, self.now)
        bots = snap["health"]["bots"]
        self.assertTrue(bots["db_ok"])
        self.assertEqual(bots["running"], 1)
        self.assertEqual(bots["stale_heartbeats"], 1)
        self.assertEqual(bots["stale"][0]["level"], "crit")

    def test_chain_debt_depth_and_level(self):
        snap = S.build_snapshot(self.root, self.now)
        row = snap["chains"]["top"][0]
        self.assertEqual(row["symbol"], "WIFUSDT")
        self.assertEqual(row["depth"], 6)
        self.assertAlmostEqual(row["debt_usd"], -2.5, places=4)
        self.assertEqual(row["level"], "crit")
        self.assertEqual(snap["chains"]["summary"]["entries_matched"], 1)

    def test_chain_debt_thresholds_relative_to_wallet(self):
        # wallet=100 => warn 3% = -$3, crit 6% = -$6 (depth 1, чтобы решал долг).
        make_fixture(self.root, self.now, chain_debt=-4.0, chain_depth_step=0,
                     wallet_usd=100.0)
        snap = S.build_snapshot(self.root, self.now)
        row = snap["chains"]["top"][0]
        self.assertAlmostEqual(row["debt_pct_wallet"], -4.0, places=4)
        self.assertEqual(row["level"], "warn")
        th = snap["chains"]["summary"]["thresholds"]
        self.assertAlmostEqual(th["chain_debt_warn_usd"], -3.0, places=4)
        self.assertAlmostEqual(th["chain_debt_crit_usd"], -6.0, places=4)

        make_fixture(self.root, self.now, chain_debt=-7.0, chain_depth_step=0,
                     wallet_usd=100.0)
        snap = S.build_snapshot(self.root, self.now)
        self.assertEqual(snap["chains"]["top"][0]["level"], "crit")

    def test_total_chain_debt_relative_to_wallet(self):
        # Порог суммарного долга понижен до 2/3%, чтобы проверить его отдельно
        # от per-chain 3/6%: долг -2.5% кошелька => total warn, цепочка ok.
        with mock.patch.object(S, "TOTAL_DEBT_WARN_PCT", 2.0), \
                mock.patch.object(S, "TOTAL_DEBT_CRIT_PCT", 3.0):
            make_fixture(self.root, self.now, chain_debt=-2.5, chain_depth_step=0,
                         wallet_usd=100.0)
            snap = S.build_snapshot(self.root, self.now)
            summary = snap["chains"]["summary"]
            self.assertAlmostEqual(summary["debt_pct_wallet"], -2.5, places=4)
            self.assertEqual(summary["total_debt_level"], "warn")
            self.assertEqual(snap["chains"]["status"], "warn")
            self.assertTrue(any("суммарный долг" in w["message"]
                                for w in snap["chains"]["warnings"]))

            make_fixture(self.root, self.now, chain_debt=-3.5, chain_depth_step=0,
                         wallet_usd=100.0)
            snap = S.build_snapshot(self.root, self.now)
            summary = snap["chains"]["summary"]
            self.assertEqual(summary["total_debt_level"], "crit")
            self.assertEqual(snap["chains"]["status"], "crit")

    def test_money_thresholds(self):
        good = S.build_snapshot(self.root, self.now)
        self.assertEqual(good["money"]["last"]["net"], 3.0)
        self.assertEqual(good["money"]["status"], "ok")

        make_fixture(self.root, self.now, net_last=-6.0)
        bad = S.build_snapshot(self.root, self.now)
        self.assertEqual(bad["money"]["status"], "crit")

    def test_quant_lock_detected_and_expiry_ignored(self):
        make_fixture(self.root, self.now, quant_locked=True, quant_recover_in=3600)
        snap = S.build_snapshot(self.root, self.now)
        quant = snap["health"]["quant"]
        self.assertEqual(quant["active_locks"], 1)
        self.assertEqual(quant["locked"][0]["symbol"], "SOLUSDT")
        self.assertEqual(sorted(quant["locked"][0]["indicators"]), ["DR", "UFR"])
        self.assertTrue(any(w["area"] == "quant" for w in snap["warnings"]))

        # recover уже прошёл -> это не активная блокировка
        make_fixture(self.root, self.now, quant_locked=True, quant_recover_in=-60)
        snap2 = S.build_snapshot(self.root, self.now)
        self.assertEqual(snap2["health"]["quant"]["active_locks"], 0)

    def test_events_parsed_with_levels(self):
        snap = S.build_snapshot(self.root, self.now)
        kinds = {e["kind"]: e for e in snap["events"]}
        self.assertEqual(kinds["SL_HIT"]["level"], "warn")
        self.assertEqual(kinds["REVERSE_CHAIN_STOP"]["level"], "crit")
        self.assertEqual(kinds["POSITION_OPEN"]["level"], "info")
        self.assertIn("BAN", kinds)
        # мусорные строки и пустые строки не превращаются в события
        self.assertTrue(all(e["kind"] for e in snap["events"]))

    def test_missing_files_are_reported_not_crashed(self):
        empty = tempfile.TemporaryDirectory()
        try:
            snap = S.build_snapshot(empty.name, self.now)
        finally:
            empty.cleanup()
        self.assertEqual(snap["status"], "crit")
        self.assertTrue(any("отсутствует" in w["message"] for w in snap["warnings"]))
        self.assertEqual(snap["chains"]["top"], [])
        self.assertEqual(snap["money"]["rows"], [])

    def test_snapshot_is_pure_read(self):
        """После сборки в каталоге не появилось новых файлов."""
        before = {os.path.join(dp, f) for dp, _, fs in os.walk(self.root) for f in fs}
        S.build_snapshot(self.root, self.now)
        after = {os.path.join(dp, f) for dp, _, fs in os.walk(self.root) for f in fs}
        self.assertEqual(before, after)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.now = 1_796_000_000.0
        make_fixture(self.root, self.now)
        self.server = SRV.create_server("127.0.0.1", 0, self.root, ttl=60)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, json.loads(r.read())

    def test_healthz(self):
        code, body = self.get("/ops/healthz")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

    def test_summary_shape(self):
        code, body = self.get("/ops/summary")
        self.assertEqual(code, 200)
        for key in ("health", "chains", "money", "events", "warnings", "status"):
            self.assertIn(key, body)
        self.assertEqual(body["chains"]["top"][0]["symbol"], "WIFUSDT")

    def test_post_is_rejected(self):
        req = urllib.request.Request(self.base + "/ops/summary", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 405)

    def test_cache_hits_once_per_ttl(self):
        cache = SRV.SnapshotCache(self.root, ttl=60)
        with mock.patch.object(SRV, "build_snapshot", wraps=SRV.build_snapshot) as spy:
            first, _ = cache.get(self.now)
            second, age = cache.get(self.now + 5)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(second["generated_at"], first["generated_at"])
        self.assertGreaterEqual(age, 0)

    def test_cache_refreshes_after_ttl(self):
        cache = SRV.SnapshotCache(self.root, ttl=10)
        with mock.patch.object(SRV, "build_snapshot", wraps=SRV.build_snapshot) as spy:
            cache.get(self.now)
            cache.get(self.now + 11)
        self.assertEqual(spy.call_count, 2)


if __name__ == "__main__":
    unittest.main()
