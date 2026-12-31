"""Stdlib unit tests для trend-модуля (без сети и без внешних зависимостей)."""
from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from services.trend.binance_client import (
    BinanceClient,
    WSManager,
    _FallbackGate,
    klines_weight,
    parse_ban_until,
)
from services.trend.config import load_config
from services.trend.indicators import (
    Candle,
    daily_vwap_cvd,
    detect_divergence,
    detect_reversal_candle,
    market_structure,
)
from services.trend.scoring import analyze_symbol, public_symbol_json
from services.trend.universe import (
    UniverseTracker,
    load_universe_from_db,
    normalize_symbols,
)


def _iso_now() -> int:
    return int(time.time() * 1000)


def make_candles(
    n: int,
    *,
    start_price: float,
    step: float,
    amplitude: float,
    noise: float,
    interval_ms: int,
    end_time_ms: int,
    taker_ratio: float = 0.65,
    volume: float = 1000.0,
    wave: float = 3.0,
) -> list[Candle]:
    start_t = end_time_ms - n * interval_ms
    out: list[Candle] = []
    for i in range(n):
        c = start_price + step * i + amplitude * math.sin(i / wave + 0.1 * i)
        if i > 0:
            o = start_price + step * (i - 1) + amplitude * math.sin((i - 1) / wave + 0.1 * (i - 1))
        else:
            o = c - step
        hi = max(o, c) + noise + abs(amplitude) * 0.2
        lo = min(o, c) - noise - abs(amplitude) * 0.2
        vol = volume * (1.5 if i == n - 1 else 1.0)
        out.append(
            Candle(
                open_time=start_t + i * interval_ms,
                open=o,
                high=hi,
                low=lo,
                close=c,
                volume=vol,
                close_time=start_t + (i + 1) * interval_ms - 1,
                quote_volume=vol * c,
                taker_buy_base=vol * taker_ratio,
                taker_buy_quote=vol * taker_ratio * c,
            )
        )
    return out


def make_metrics(now_ms: int, *, funding_rate: str = "0.0001", current_funding: str = "0.0001"):
    now1 = now_ms // 3_600_000 * 3_600_000
    oi = [
        {"sumOpenInterest": str(1000 + i * 8), "sumOpenInterestValue": "1000",
         "timestamp": now1 - (10 - i) * 3_600_000}
        for i in range(12)
    ]
    taker = [
        {"buySellRatio": "1.15", "buyVol": "100", "sellVol": "90",
         "timestamp": now1 - (10 - i) * 3_600_000}
        for i in range(12)
    ]
    g = [
        {"longAccount": "0.55", "shortAccount": "0.45", "longShortRatio": "1.22",
         "timestamp": now1 - (10 - i) * 3_600_000}
        for i in range(12)
    ]
    t = [
        {"longAccount": "0.52", "shortAccount": "0.48", "longShortRatio": "1.08",
         "timestamp": now1 - (10 - i) * 3_600_000}
        for i in range(12)
    ]
    hist = [
        {"fundingRate": funding_rate, "fundingTime": now1 - (10 - i) * 8 * 3_600_000}
        for i in range(10)
    ]
    return {
        "oi_1h": oi, "oi_4h": oi[-6:],
        "global_1h": g, "global_4h": g[-6:],
        "top_1h": t, "top_4h": t[-6:],
        "taker_1h": taker, "taker_4h": taker[-6:],
        "premium": {"lastFundingRate": current_funding, "markPrice": "100"},
        "funding_history": hist,
    }


def make_dataset(now_ms: int, *, direction: int, with_metrics: bool = True, with_forming: bool = False):
    now4 = now_ms // (4 * 3_600_000) * (4 * 3_600_000)
    now1 = now_ms // 3_600_000 * 3_600_000
    now15 = now_ms // 900_000 * 900_000
    if direction > 0:
        c4 = make_candles(260, start_price=100, step=0.6, amplitude=2.0, noise=0.5,
                          interval_ms=4 * 3_600_000, end_time_ms=now4)
        c1 = make_candles(120, start_price=c4[-1].close - 0.6 * 119, step=0.6, amplitude=0.8,
                          noise=0.2, interval_ms=3_600_000, end_time_ms=now1)
        c15 = make_candles(100, start_price=c4[-1].close - 0.1 * 99, step=0.1, amplitude=0.3,
                           noise=0.1, interval_ms=900_000, end_time_ms=now15)
    else:
        c4 = make_candles(260, start_price=400, step=-0.6, amplitude=2.0, noise=0.5,
                          interval_ms=4 * 3_600_000, end_time_ms=now4)
        c1 = make_candles(120, start_price=c4[-1].close + 0.6 * 119, step=-0.6, amplitude=0.8,
                          noise=0.2, interval_ms=3_600_000, end_time_ms=now1)
        c15 = make_candles(100, start_price=c4[-1].close + 0.1 * 99, step=-0.1, amplitude=0.3,
                           noise=0.1, interval_ms=900_000, end_time_ms=now15)
    forming = {"4h": None, "1h": None, "15m": None}
    if with_forming:
        last = c4[-1]
        forming["4h"] = Candle(
            open_time=last.open_time + 4 * 3_600_000,
            open=last.close,
            high=last.close + 0.8,
            low=last.close - 0.2,
            close=last.close + 0.6,
            volume=1200,
            close_time=last.close_time + 4 * 3_600_000,
            quote_volume=1200 * last.close,
            taker_buy_base=800,
            taker_buy_quote=800 * last.close,
        )
    metrics = make_metrics(now_ms) if with_metrics else {
        "oi_1h": [], "oi_4h": [], "global_1h": [], "global_4h": [],
        "top_1h": [], "top_4h": [], "taker_1h": [], "taker_4h": [],
        "premium": {}, "funding_history": [],
    }
    return {"4h": c4, "1h": c1, "15m": c15}, forming, metrics


class IndicatorTests(unittest.TestCase):
    def test_detect_bullish_divergence(self):
        highs = [10.0, 10.2, 10.4, 10.6, 10.8, 11.0, 11.2]
        lows = [9.0, 8.8, 8.5, 8.7, 8.2, 8.0, 8.3]
        rsi = [50, 50, 30, 35, 40, 45, 45]
        div = detect_divergence(highs, lows, rsi, left=1, right=1, min_price_diff_pct=0.05)
        self.assertTrue(div["bullish"])
        self.assertFalse(div["bearish"])

    def test_detect_bearish_divergence(self):
        highs = [10.0, 10.5, 10.0, 10.2, 10.0, 10.8, 10.2]
        lows = [9.0, 8.9, 8.8, 8.7, 8.6, 8.5, 8.4]
        rsi = [50, 70, 60, 70, 60, 60, 60]
        div = detect_divergence(highs, lows, rsi, left=1, right=1, min_price_diff_pct=0.05)
        self.assertTrue(div["bearish"])
        self.assertFalse(div["bullish"])

    def test_market_structure_hh_hl(self):
        highs = [1.0, 2.0, 1.0, 3.0, 1.0, 4.0, 1.0]
        lows = [1.0, 0.8, 0.7, 0.9, 0.8, 1.0, 0.9]
        st = market_structure(highs, lows, left=1, right=1, tolerance_pct=0.0)
        self.assertEqual(st["label"], "HH/HL")
        self.assertAlmostEqual(st["score"], 1.0)

    def test_daily_vwap_cvd_uses_utc_day_and_taker_buy(self):
        day = 1_700_006_400_000  # произвольная полночь UTC
        candles = [
            Candle(day, 100, 102, 99, 101, 10, day + 899_999, 1000, 7, 700),
            Candle(day + 900_000, 101, 103, 100, 102, 20, day + 1_799_999, 2000, 12, 1200),
        ]
        res = daily_vwap_cvd(candles, day)
        expected_vwap = ((100.6666666667 * 10) + (101.6666666667 * 20)) / 30
        self.assertAlmostEqual(res["vwap"], expected_vwap, places=5)
        # delta = 2*taker_buy - volume: (14-10)+(24-20)=8
        self.assertAlmostEqual(res["cvd"], 8.0)
        self.assertEqual(res["candles"], 2)
        # Свеча предыдущего дня не участвует
        prev = Candle(day - 900_000, 50, 60, 40, 55, 100, day - 1, 5000, 90, 4500)
        res2 = daily_vwap_cvd([prev] + candles, day)
        self.assertAlmostEqual(res2["vwap"], expected_vwap, places=5)
        self.assertEqual(res2["candles"], 2)

    def test_reversal_candle_hammer_with_volume(self):
        candles = []
        for i in range(10):
            candles.append(Candle(i * 1000, 100, 100.5, 99.5, 100, 100, i * 1000 + 999))
        candles.append(Candle(10_000, 100.0, 101.2, 98.0, 101.0, 300, 10_999))
        rev = detect_reversal_candle(candles, volume_ma_period=10, volume_mult=1.5, wick_mult=2.0)
        self.assertIsNotNone(rev)
        self.assertEqual(rev["direction"], "UP")
        self.assertEqual(rev["pattern"], "hammer")


class ScoringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = load_config()
        cls.now = _iso_now()

    def test_strong_up_trend(self):
        closed, forming, metrics = make_dataset(self.now, direction=1)
        a = analyze_symbol("TESTUSDT", self.now, closed, forming, metrics, self.cfg)
        self.assertEqual(a["trend"], "STRONG_UP")
        self.assertGreaterEqual(a["trend_score"], 50)
        self.assertLessEqual(a["trend_score"], 100)
        self.assertGreaterEqual(a["trend_strength"], 40)
        self.assertEqual(a["recommendation"], "TREND_LONG")
        self.assertFalse(a["preliminary"])
        self.assertIn("EMA bull stack", a["signals"])
        self.assertIn("price above VWAP", a["signals"])
        self.assertEqual(a["meta"]["funding_rate"], 0.0001)

    def test_strong_down_trend(self):
        closed, forming, metrics = make_dataset(self.now, direction=-1)
        a = analyze_symbol("TESTUSDT", self.now, closed, forming, metrics, self.cfg)
        self.assertEqual(a["trend"], "STRONG_DOWN")
        self.assertLessEqual(a["trend_score"], -50)
        self.assertGreaterEqual(a["trend_strength"], 40)
        self.assertEqual(a["recommendation"], "TREND_SHORT")
        self.assertIn("EMA bear stack", a["signals"])

    def test_flat_low_adx(self):
        now4 = self.now // (4 * 3_600_000) * (4 * 3_600_000)
        now1 = self.now // 3_600_000 * 3_600_000
        now15 = self.now // 900_000 * 900_000
        c4 = []
        start_t = now4 - 260 * 4 * 3_600_000
        for i in range(260):
            mid = 100.0 + math.sin(i / 2.0) * 0.15
            c4.append(Candle(
                start_t + i * 4 * 3_600_000,
                mid, mid + 0.4, mid - 0.4, mid + math.sin((i + 1) / 2.0) * 0.1,
                1000, start_t + (i + 1) * 4 * 3_600_000 - 1,
            ))
        c1 = make_candles(120, start_price=100.0, step=0.0, amplitude=0.1, noise=0.1,
                          interval_ms=3_600_000, end_time_ms=now1)
        c15 = make_candles(100, start_price=100.0, step=0.0, amplitude=0.05, noise=0.05,
                           interval_ms=900_000, end_time_ms=now15)
        metrics = make_metrics(self.now)
        a = analyze_symbol("TESTUSDT", self.now, {"4h": c4, "1h": c1, "15m": c15},
                           {"4h": None, "1h": None, "15m": None}, metrics, self.cfg)
        self.assertEqual(a["trend"], "FLAT")
        self.assertLess(abs(a["trend_score"]), 20)
        self.assertEqual(a["recommendation"], "NO_TRADE")
        self.assertLess(a["meta"]["adx"], 20)

    def test_early_block_preliminary(self):
        closed, forming, metrics = make_dataset(self.now, direction=1, with_forming=True)
        a = analyze_symbol("TESTUSDT", self.now, closed, forming, metrics, self.cfg)
        self.assertFalse(a["preliminary"])
        self.assertIn("early", a)
        self.assertIsNotNone(a["early"])
        self.assertTrue(a["early"]["preliminary"])
        self.assertEqual(a["early"]["symbol"], "TESTUSDT")
        # Основной блок считается без формирующейся свечи, early — с ней.
        self.assertEqual(a["time"], a["early"]["time"])

    def test_reversal_funding_and_crowd_skew(self):
        closed, forming, _ = make_dataset(self.now, direction=1)
        metrics = make_metrics(self.now, funding_rate="0.0001", current_funding="0.001")
        now1 = self.now // 3_600_000 * 3_600_000
        # Разница global vs top растёт: 68-50=18pp -> 70-50=20pp
        metrics["global_1h"] = [
            {"longAccount": "0.68" if i == len(metrics["global_1h"]) - 3 else "0.70",
             "shortAccount": "0.30", "timestamp": now1 - (10 - i) * 3_600_000}
            for i in range(len(metrics["global_1h"]))
        ]
        a = analyze_symbol("TESTUSDT", self.now, closed, forming, metrics, self.cfg)
        keys = {s["key"]: s["direction"] for s in a["_reasons"]["reversal_breakdown"]["signals"]}
        self.assertEqual(keys.get("funding_extreme"), "DOWN")
        self.assertEqual(keys.get("crowd_skew"), "DOWN")
        self.assertGreaterEqual(a["reversal_probability"], 20)
        self.assertEqual(a["reversal_direction"], "DOWN")
        self.assertGreaterEqual(a["reversal_probability"], 0)
        self.assertLessEqual(a["reversal_probability"], 100)

    def test_output_schema_and_public_json(self):
        closed, forming, metrics = make_dataset(self.now, direction=1, with_forming=True)
        a = analyze_symbol("TESTUSDT", self.now, closed, forming, metrics, self.cfg)
        pub = public_symbol_json(a)
        required = [
            "symbol", "time", "trend", "trend_score", "trend_strength",
            "reversal_probability", "reversal_direction", "preliminary",
            "signals", "recommendation",
        ]
        for key in required:
            self.assertIn(key, pub)
        self.assertTrue(all(not k.startswith("_") for k in pub))
        self.assertTrue(math.isfinite(float(pub["trend_score"])))
        self.assertIsInstance(pub["signals"], list)
        json.dumps(pub, allow_nan=False)

    def test_insufficient_bars_raises(self):
        closed, forming, metrics = make_dataset(self.now, direction=1)
        closed["4h"] = closed["4h"][-100:]
        with self.assertRaises(ValueError):
            analyze_symbol("TESTUSDT", self.now, closed, forming, metrics, self.cfg)


class UniverseTests(unittest.TestCase):
    def test_normalize_symbols(self):
        self.assertEqual(
            normalize_symbols(["btcusdt", ("ethusdt",), "", None, "bad-sym", "1000pepeusdt"]),
            ["1000PEPEUSDT", "BTCUSDT", "ETHUSDT"],
        )

    def test_load_and_dynamic_refresh(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "bots.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE bots (id INTEGER PRIMARY KEY, symbol TEXT)")
            con.execute("INSERT INTO bots(symbol) VALUES ('BTCUSDT'),('ETHUSDT'),('BTCUSDT')")
            con.commit()
            con.close()
            self.assertEqual(load_universe_from_db(db), ["BTCUSDT", "ETHUSDT"])

            tracker = UniverseTracker(db)
            r1 = tracker.refresh()
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["symbols"], ["BTCUSDT", "ETHUSDT"])
            self.assertEqual(r1["added"], ["BTCUSDT", "ETHUSDT"])

            con = sqlite3.connect(db)
            con.execute("INSERT INTO bots(symbol) VALUES ('SOLUSDT')")
            con.execute("DELETE FROM bots WHERE symbol='ETHUSDT'")
            con.commit()
            con.close()
            r2 = tracker.refresh()
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["added"], ["SOLUSDT"])
            self.assertEqual(r2["removed"], ["ETHUSDT"])
            self.assertEqual(r2["symbols"], ["BTCUSDT", "SOLUSDT"])

    def test_missing_db_is_error_not_crash(self):
        tracker = UniverseTracker("/nonexistent/path/bot.db")
        res = tracker.refresh()
        self.assertFalse(res["ok"])
        self.assertIn("database not found", str(res["error"]))


class ClientHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = load_config()

    def test_weights_and_ban_parser(self):
        self.assertEqual(klines_weight(5), 1)
        self.assertEqual(klines_weight(100), 2)
        self.assertEqual(klines_weight(300), 2)
        self.assertEqual(klines_weight(500), 5)
        self.assertEqual(klines_weight(1500), 10)
        self.assertEqual(parse_ban_until("IP banned until 1787463454222"), 1787463454222)
        self.assertIsNone(parse_ban_until("no ban here"))

    def test_fallback_gate_ban_and_weight_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "binance_gate_live.json"
            gate = _FallbackGate(path)
            self.assertFalse(gate.is_banned())
            gate.record_ban(_iso_now() + 60_000)
            self.assertTrue(gate.is_banned())
            self.assertGreater(gate.get_status()["ban_until_ms"], _iso_now())
            gate2 = _FallbackGate(path)
            as_ok, reason = gate2.check_and_reserve(1, is_critical=True)
            self.assertFalse(as_ok)
            self.assertIn("banned until", reason)

    def test_ws_manager_url_and_message_parsing(self):
        wm = WSManager(self.cfg)
        self.assertIn("/stream?streams=btcusdt@kline_4h/ethusdt@kline_1h", wm._combined_url(
            ["btcusdt@kline_4h", "ethusdt@kline_1h"]
        ))
        got = []
        raw = {
            "stream": "btcusdt@kline_4h",
            "data": {
                "e": "kline", "s": "BTCUSDT",
                "k": {"t": 1000, "T": 2000, "s": "BTCUSDT", "i": "4h",
                      "o": "1", "h": "2", "l": "0.5", "c": "1.5",
                      "v": "10", "q": "15", "V": "6", "Q": "9", "x": False},
            },
        }
        wm._handle_raw(json.dumps(raw), lambda s, tf, c, closed: got.append((s, tf, c, closed)))
        self.assertEqual(len(got), 1)
        sym, tf, candle, closed = got[0]
        self.assertEqual((sym, tf, closed), ("BTCUSDT", "4h", False))
        self.assertEqual(candle.close, 1.5)
        self.assertEqual(candle.taker_buy_base, 6.0)

    def test_client_constructs_without_network(self):
        with tempfile.TemporaryDirectory() as td:
            client = BinanceClient(self.cfg, env="testnet", gate_file=Path(td) / "gate.json")
            self.assertEqual(client.base, self.cfg["exchange"]["fapi_base"])
            self.assertEqual(client.gate_path, Path(td) / "gate.json")
            self.assertFalse(client.gate.is_banned())


class AppSnapshotTests(unittest.TestCase):
    def test_sanitize_interval_and_snapshot(self):
        from services.trend.app import SymbolState, TrendService, parse_interval_ms, sanitize_json

        self.assertEqual(parse_interval_ms("15m"), 900_000)
        self.assertEqual(parse_interval_ms("4h"), 14_400_000)
        clean = sanitize_json({"a": float("nan"), "b": [1, float("inf"), 2], "c": "x"})
        self.assertEqual(clean, {"a": None, "b": [1, None, 2], "c": "x"})

        with tempfile.TemporaryDirectory() as td:
            cfg = load_config()
            now = _iso_now()
            svc = TrendService(
                cfg,
                env="testnet",
                db_path=Path(td) / "bot.db",
                gate_file=Path(td) / "gate.json",
                snapshot_file=Path(td) / "trend_testnet.json",
                decisions_file=Path(td) / "decisions.jsonl",
                lock_file=Path(td) / "lock",
            )
            closed, forming, metrics = make_dataset(now, direction=1, with_forming=True)
            a = analyze_symbol("TESTUSDT", now, closed, forming, metrics, cfg)
            st = SymbolState("TESTUSDT", cfg)
            st.warmed = True
            svc.states["TESTUSDT"] = st
            svc.analyses["TESTUSDT"] = a
            svc.tracker.symbols = ["TESTUSDT"]
            svc.initial_warmup_done = True
            svc.first_ok_published = True
            snap = svc._write_snapshot(now)
            loaded = json.loads(Path(svc.snapshot_file).read_text(encoding="utf-8"))
            self.assertEqual(loaded["status"], "ok")
            self.assertEqual(loaded["env"], "testnet")
            self.assertEqual(loaded["auto_mode"]["start_score"], 50.0)
            self.assertEqual(loaded["config"]["auto_mode"]["stop_max_reversal"], 60.0)
            self.assertIn("TESTUSDT", loaded["symbols"])
            self.assertFalse(loaded["symbols"]["TESTUSDT"]["preliminary"])
            self.assertTrue(loaded["symbols"]["TESTUSDT"]["early"]["preliminary"])
            self.assertEqual(snap["stats"]["symbols_ready"], 1)


if __name__ == "__main__":
    unittest.main()
