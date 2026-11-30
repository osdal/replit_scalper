"""Тесты chain_debt_snapshot (моки, без сети).

Запуск: cd bot && python -m pytest tests/test_chain_debt_snapshot.py -q
"""
import csv
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chain_debt_snapshot as cds  # noqa: E402


def _state(sym, step, qty, entry, reverse=True, realized=0.0, **extra):
    d = {
        "symbol": sym,
        "is_reverse": reverse,
        "reverse_chain_step": step,
        "remaining_qty": qty,
        "entry_price": entry,
        "realized_pnl": realized,
    }
    d.update(extra)
    return d


def _account(positions, wallet):
    return {
        "totalWalletBalance": str(wallet),
        "positions": [
            {
                "symbol": s,
                "positionAmt": str(amt),
                "notional": str(notional),
                "unrealizedProfit": str(upnl),
            }
            for s, amt, notional, upnl in positions
        ],
    }


NOW = datetime(2026, 11, 30, 14, 5, 0, tzinfo=timezone.utc)


def test_build_row_basic():
    states = [
        _state("WLFIUSDT", 6, 789.0, 0.01529),   # depth 7
        _state("BCHUSDT", 3, 0.129, 215.17),     # depth 4
        _state("TRXUSDT", 1, 39.0, 0.29869),     # depth 2
    ]
    account = _account([
        ("WLFIUSDT", 789.0, 10.08, 1.9877),
        ("BCHUSDT", 0.129, 26.90, -0.8591),
        ("TRXUSDT", 39.0, 11.53, 0.1150),
    ], wallet=48.7408)

    row = cds.build_row(states, account, NOW)

    assert row["ts_utc"] == "2026-11-30T14:05:00Z"
    assert row["chains"] == 3
    assert row["chains_depth_ge4"] == 2
    assert row["sum_notional_usd"] == round(10.08 + 26.90 + 11.53, 4)
    assert row["sum_realized_state_usd"] == 0.0
    assert row["realized_state_ok"] == 0
    assert row["sum_unrealized_usd"] == round(1.9877 - 0.8591 + 0.1150, 4)
    assert row["wallet_usd"] == 48.7408


def test_notional_fallback_when_symbol_missing():
    states = [_state("FOOUSDT", 3, 100.0, 0.5)]
    account = _account([], wallet=10.0)

    row = cds.build_row(states, account, NOW)

    assert row["chains"] == 1
    assert row["chains_depth_ge4"] == 1
    assert row["sum_notional_usd"] == 50.0  # 100 * 0.5
    assert row["sum_unrealized_usd"] == 0.0


def test_closed_state_excluded():
    states = [
        _state("AUSDT", 3, 0.0, 1.0),    # закрыта
        _state("BUSDT", 3, 10.0, 1.0),
    ]
    account = _account([("BUSDT", 10.0, 10.0, 0.0)], wallet=5.0)

    row = cds.build_row(states, account, NOW)

    assert row["chains"] == 1
    assert row["chains_depth_ge4"] == 1


def test_cumulative_field_detected():
    states = [
        _state("AUSDT", 3, 10.0, 1.0, net_realized=-2.5),
        _state("BUSDT", 4, 10.0, 1.0, net_realized=-1.25),
    ]
    account = _account([("AUSDT", 10.0, 10.0, 0.0),
                        ("BUSDT", 10.0, 10.0, 0.0)], wallet=20.0)

    row = cds.build_row(states, account, NOW)

    assert row["realized_state_ok"] == 1
    assert row["sum_realized_state_usd"] == -3.75


def test_non_reverse_state_is_depth_one():
    states = [_state("AUSDT", 5, 10.0, 1.0, reverse=False)]
    account = _account([("AUSDT", 10.0, 10.0, 0.0)], wallet=1.0)

    row = cds.build_row(states, account, NOW)

    assert row["chains"] == 1
    assert row["chains_depth_ge4"] == 0


def test_load_states(tmp_path):
    d = tmp_path / "states"
    d.mkdir()
    (d / "state_live_wlfiusdt.json").write_text(
        json.dumps(_state("ignored", 6, 1.0, 1.0)), encoding="utf-8")
    (d / "state_live_bchusdt.json").write_text("{bad json", encoding="utf-8")

    states = cds.load_states(str(d / "state_live_*.json"))

    assert len(states) == 1
    assert states[0]["symbol"] == "WLFIUSDT"


def test_append_row_header_once(tmp_path):
    path = str(tmp_path / "chain_debt_live.csv")
    row = cds.build_row([_state("AUSDT", 3, 10.0, 1.0)],
                        _account([("AUSDT", 10.0, 10.0, 0.0)], 5.0), NOW)
    cds.append_row(row, path)
    cds.append_row(row, path)

    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    with open(path, encoding="utf-8") as fh:
        assert fh.readline().strip().split(",") == cds.HEADER


def test_gate_blocked(tmp_path, monkeypatch):
    gate = tmp_path / "gate.json"
    monkeypatch.setattr(cds, "GATE_GLOB", str(tmp_path / "gate*.json"))
    now = time.time()

    gate.write_text(json.dumps({"ts": now, "used_weight_1m": 1000,
                                "ban_until_ms": 0}), encoding="utf-8")
    assert cds.gate_blocked(now) is True

    gate.write_text(json.dumps({"ts": now, "used_weight_1m": 100,
                                "ban_until_ms": int(now * 1000) + 60_000}),
                    encoding="utf-8")
    assert cds.gate_blocked(now) is True

    gate.write_text(json.dumps({"ts": now, "used_weight_1m": 100,
                                "ban_until_ms": 0}), encoding="utf-8")
    assert cds.gate_blocked(now) is False

    gate.write_text(json.dumps({"ts": now - 120, "used_weight_1m": 5000,
                                "ban_until_ms": 0}), encoding="utf-8")
    assert cds.gate_blocked(now) is False


def _income(sym, typ, amount, ts, tran=1):
    return {"symbol": sym, "incomeType": typ, "income": str(amount),
            "time": ts, "tranId": tran}


def test_sum_income_filters_symbols_type_and_entry_time():
    rows = [
        _income("AUSDT", "REALIZED_PNL", -1.0, 1000),   # до entry A -> нет
        _income("AUSDT", "REALIZED_PNL", -2.0, 1500),
        _income("AUSDT", "COMMISSION", -0.5, 1500),
        _income("AUSDT", "FUNDING_FEE", -0.25, 1600),
        _income("AUSDT", "TRANSFER", 99.0, 1500),       # не тот тип
        _income("BUSDT", "REALIZED_PNL", -7.0, 1500),   # не в цепочках
    ]
    entry_ms = {"AUSDT": 1500}

    assert cds.sum_income_for_symbols(rows, entry_ms) == -2.75
    assert cds.sum_income_for_symbols(rows, entry_ms, end_ms=1550) == -2.5


def test_fetch_income_first_run_newest_first_and_dedups(tmp_path):
    calls = []

    def fake_fetch(path, params):
        calls.append(dict(params))
        end = params["endTime"]
        # 1000 строк на страницу, кроме последней (999)
        n = 1000 if len(calls) < 3 else 999
        start = end - n + 1
        return [_income("AUSDT", "REALIZED_PNL", -0.001, start + i, start + i)
                for i in range(n)]

    rows, pages, weight, cfrom, cto = cds.fetch_income(
        {"AUSDT": 1000}, 5000, state_path=str(tmp_path / "income.json"),
        budget=90, fetch=fake_fetch, gate_check=lambda: False)

    assert pages == 3
    assert weight == 90
    assert "startTime" not in calls[0] and calls[0]["endTime"] == 5000
    assert calls[1]["endTime"] == calls[0]["endTime"] - 1000
    assert len(rows) == 2999
    assert cfrom == 5000 - 2999 + 1
    assert cto == 5000


def test_fetch_income_next_run_fetches_new_then_backfills(tmp_path):
    state = tmp_path / "income.json"
    state.write_text(json.dumps({
        "covered_from": 3000, "covered_to": 5000,
        "rows": [_income("AUSDT", "REALIZED_PNL", -1.0, 4500, 4500)],
    }), encoding="utf-8")
    calls = []

    def fake_fetch(path, params):
        calls.append(dict(params))
        if "startTime" in params:
            return [_income("AUSDT", "REALIZED_PNL", -0.5, 5001, 5001),
                    _income("AUSDT", "REALIZED_PNL", -0.5, 5002, 5002)]
        end = params["endTime"]
        return [_income("AUSDT", "REALIZED_PNL", -0.25, 2000 + i, 2000 + i)
                for i in range(end - 2000 + 1)]

    rows, pages, weight, cfrom, cto = cds.fetch_income(
        {"AUSDT": 2000}, 6000, state_path=str(state),
        budget=90, fetch=fake_fetch, gate_check=lambda: False)

    assert calls[0] == {"startTime": 5001, "endTime": 6000, "limit": 1000}
    assert pages == 2 and weight == 60
    assert cfrom == 2000 and cto == 6000
    assert len(rows) == 1 + 2 + 1000


def test_fetch_income_budget_caps_pages(tmp_path):
    calls = []

    def fake_fetch(path, params):
        calls.append(params)
        end = params["endTime"]
        return [_income("AUSDT", "REALIZED_PNL", 0.0, end - 999 + i, i)
                for i in range(1000)]

    rows, pages, weight, _, _ = cds.fetch_income(
        {"AUSDT": 0}, 10**12, state_path=str(tmp_path / "income.json"),
        budget=30, fetch=fake_fetch, gate_check=lambda: False)

    assert (pages, weight) == (1, 30)
    assert len(rows) == 1000


def test_fetch_income_skips_when_gate_blocked(tmp_path):
    def boom(*_a, **_k):
        raise AssertionError("fetch must not be called when gate blocked")

    rows, pages, weight, _, _ = cds.fetch_income(
        {"AUSDT": 1000}, 5000, state_path=str(tmp_path / "income.json"),
        fetch=boom, gate_check=lambda: True)

    assert (rows, pages, weight) == ([], 0, 0)


def test_open_chain_entry_ms_uses_open_trade_entry_time(tmp_path):
    db = tmp_path / "bot_live.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, symbol TEXT, "
                "entry_time TEXT, is_open INTEGER)")
    con.execute("INSERT INTO trades VALUES (1, 'AUSDT', '2026-11-28T20:30:00', 0)")
    con.execute("INSERT INTO trades VALUES (2, 'AUSDT', '2026-11-29T13:20:00', 1)")
    con.execute("INSERT INTO trades VALUES (3, 'BUSDT', '2026-11-29T10:00:00', 1)")
    con.commit()
    con.close()
    states = [
        _state("AUSDT", 3, 10.0, 1.0),
        _state("BUSDT", 3, 0.0, 1.0),   # закрыта -> не нужна
    ]

    entry = cds.open_chain_entry_ms(states, str(db))

    assert set(entry) == {"AUSDT"}
    assert entry["AUSDT"] == cds._parse_utc_ms("2026-11-29T13:20:00")


def test_build_row_income_empty_means_not_measured():
    states = [_state("AUSDT", 3, 10.0, 1.0)]
    account = _account([("AUSDT", 10.0, 10.0, 0.0)], 5.0)

    assert cds.build_row(states, account, NOW)["sum_realized_income_usd"] == ""
    assert cds.build_row(states, account, NOW,
                         income_usd=0.0)["sum_realized_income_usd"] == 0.0
    assert cds.build_row(states, account, NOW,
                         income_usd=-1.23456)["sum_realized_income_usd"] == -1.2346

