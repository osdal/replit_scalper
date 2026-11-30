#!/usr/bin/env python3
"""Снимок «долга» reverse-цепочек: state-файлы + один запрос к Binance -> CSV.

Запускать раз в N минут (cron не ставится этим скриптом). Пропуск при
used_weight >= 1000 или активном бане по gate-файлам.

Без --with-income один сетевой вызов — `/fapi/v2/account` (вес 5): он отдаёт
и кошелёк (totalWalletBalance), и позиции с mark-нотионалом и unrealized,
поэтому отдельный positionRisk не нужен.

ВАЖНО про «Σ реализованного убытка»:
    state-файл НЕ хранит накопленный реализованный убыток цикла. Поле
    `realized_pnl` — результат ТЕКУЩЕЙ ноги и сбрасывается на каждом реверсе
    (на 30.11 у всех 28 цепочек 0.0). Кумулятивный net_realized считается в
    рантайме из биржевых филлов (`tracker.cycle_realized_net`) и в state не
    пишется. Поэтому колонка `sum_realized_state_usd` = сумма per-leg
    `realized_pnl`, а `realized_state_ok=0` явно помечает, что это НЕ долг
    цикла. Если в state появится кумулятивное поле (net_realized и т.п.),
    скрипт начнёт суммировать его и выставит `realized_state_ok=1`.

Режим --with-income (раз в час):
    один endpoint income БЕЗ symbol, страницы по времени, бюджет <=90 weight
    (3 страницы по 30). Пропуск при used_weight >= 1000 или бане. Для каждого
    символа открытой цепочки берётся `trades.entry_time` его цикла, затем
    суммируются REALIZED_PNL + COMMISSION + FUNDING_FEE с этого момента.
    Колонка `sum_realized_income_usd`; пусто, если income не запрашивался
    (обычный режим/пропуск) — это «данных нет», а не ноль.

    История income копится в `--income-state` (по умолчанию
    data/chain_debt_income_live.json). Первый запуск берёт свежие 3 страницы,
    следующие — новые строки вперёд и остатком бюджета добирают историю вглубь
    до самой ранней entry_time. Пока история не покрывает entry_time,
    `income_complete=0`, а `income_covered_from` показывает, с какого момента
    сумма полная; после 1–2 hourly-запусков становится 1. Это позволяет не
    выходить за 90 weight и не терять старые цепочки.

Запуск:
    python3 bot/chain_debt_snapshot.py --dry-run
    python3 bot/chain_debt_snapshot.py            # живой запрос + append в CSV
    python3 bot/chain_debt_snapshot.py --with-income --dry-run
    python3 bot/chain_debt_snapshot.py --account-cache /tmp/account.json \
        --income-cache /tmp/income.json --with-income --dry-run
"""
import argparse
import csv
import glob
import hashlib
import hmac
import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_GLOB = os.path.join(ROOT, "bot", "state_live_*.json")
GATE_GLOB = os.path.join(ROOT, "bot", "data", "binance_gate_live.json.*")
CSV_PATH = os.path.join(ROOT, "data", "chain_debt_live.csv")
DB_PATH = os.path.join(ROOT, "data", "bot_live.db")
INCOME_STATE_PATH = os.path.join(ROOT, "data", "chain_debt_income_live.json")
WEIGHT_SKIP_AT = 1000
ACCOUNT_PATH = "/fapi/v2/account"
ACCOUNT_WEIGHT = 5
INCOME_PATH = "/fapi/v1/income"
INCOME_WEIGHT_PER_PAGE = 30
INCOME_BUDGET_DEFAULT = 90
INCOME_LIMIT = 1000
INCOME_TYPES = ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")
# Поля, которыми state мог бы хранить кумулятивный результат цикла.
CUM_KEYS = ("net_realized", "cycle_realized", "cycle_realized_pnl",
            "realized_total", "cum_realized")
HEADER = [
    "ts_utc",
    "chains",
    "chains_depth_ge4",
    "sum_notional_usd",
    "sum_realized_state_usd",
    "realized_state_ok",
    "sum_unrealized_usd",
    "wallet_usd",
    "sum_realized_income_usd",
    "income_complete",
    "income_covered_from",
]


def gate_blocked(now: float = None) -> bool:
    """True если общий вес >=1000 или активен бан по gate-файлам."""
    now = time.time() if now is None else now
    for p in glob.glob(GATE_GLOB):
        try:
            d = json.load(open(p))
        except Exception:
            continue
        if now - float(d.get("ts", 0)) > 30:
            continue
        if int(d.get("used_weight_1m", 0) or 0) >= WEIGHT_SKIP_AT:
            return True
        if float(d.get("ban_until_ms", 0) or 0) > now * 1000:
            return True
    return False


def _env() -> dict:
    env = {}
    path = os.path.join(ROOT, f".env.{os.getenv('BOT_ENV', 'live')}")
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def signed_get(path: str, params: dict = None) -> dict:
    env = _env()
    q = {"timestamp": int(time.time() * 1000), "recvWindow": 5000}
    q.update(params or {})
    qs = urllib.parse.urlencode(q)
    sig = hmac.new(env["BINANCE_API_SECRET"].encode(), qs.encode(),
                   hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        f"https://fapi.binance.com{path}?{qs}&signature={sig}",
        headers={"X-MBX-APIKEY": env["BINANCE_API_KEY"]})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def open_chain_entry_ms(states: list, db_path: str = DB_PATH) -> dict:
    """symbol -> entry_time (ms UTC) строки trades, открытой для цепочки.

    `trades.entry_time` — вход ВСЕЙ цепочки (не текущей ноги); state.opened_at
    для reverse-ноги уже сдвинут. Если строки в БД нет — символ пропускается,
    чтобы не подставить неверное окно.
    """
    symbols = sorted({s.get("symbol") for s in states
                      if _f(s.get("remaining_qty")) > 0 and s.get("symbol")})
    if not symbols or not os.path.exists(db_path):
        return {}
    out = {}
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for sym in symbols:
                row = con.execute(
                    "SELECT entry_time FROM trades WHERE symbol=? AND is_open=1 "
                    "ORDER BY id DESC LIMIT 1", (sym,)).fetchone()
                if not row or not row[0]:
                    continue
                ts = _parse_utc_ms(row[0])
                if ts is not None:
                    out[sym] = ts
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    return out


def _parse_utc_ms(value: str):
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _income_key(r: dict) -> tuple:
    return (r.get("tranId"), r.get("incomeType"), int(r.get("time") or 0),
            r.get("income"), r.get("symbol"))


def _merge_rows(rows: list, page: list) -> None:
    seen = {_income_key(r) for r in rows}
    for r in page:
        k = _income_key(r)
        if k not in seen:
            seen.add(k)
            rows.append(r)


def load_income_state(path: str = INCOME_STATE_PATH) -> dict:
    try:
        d = json.load(open(path, encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("rows"), list):
            return d
    except Exception:
        pass
    return {"rows": [], "covered_from": None, "covered_to": None}


def save_income_state(path: str, rows: list, covered_from, covered_to) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rows = sorted(rows, key=lambda r: int(r.get("time") or 0))
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"covered_from": covered_from, "covered_to": covered_to,
                   "rows": rows}, fh)
    os.replace(tmp, path)


def fetch_income(entry_ms: dict, now_ms: int, state_path: str = INCOME_STATE_PATH,
                 budget: int = INCOME_BUDGET_DEFAULT, fetch=None,
                 gate_check=None) -> tuple:
    """Обновить локальный кэш income и вернуть (rows, pages, weight, from, to).

    Один endpoint без symbol. Бюджет <=90 weight (3 страницы по 30). Первый
    запуск берёт СВЕЖИЕ страницы (endTime назад), дальше — новые вперёд и
    остатком бюджета добирает историю вглубь. Так сумма с entry_time сходится
    за несколько hourly-запусков, не выходя за бюджет. Дедуп по
    (tranId, incomeType, time, income, symbol): REALIZED и COMMISSION одного
    филла делят tranId. Перед каждой страницей — gate (>=1000/бан).
    """
    fetch = fetch or signed_get
    gate_check = gate_check or gate_blocked
    max_pages = max(1, int(budget) // INCOME_WEIGHT_PER_PAGE)
    st = load_income_state(state_path)
    rows = list(st.get("rows") or [])
    covered_from = st.get("covered_from")
    covered_to = st.get("covered_to")
    desired = min(entry_ms.values()) if entry_ms else now_ms
    pages = 0
    first_run = covered_to is None

    # 1) Новые строки вперёд (обычный hourly-режим).
    if not first_run:
        cursor = int(covered_to) + 1
        while cursor <= now_ms and pages < max_pages and not gate_check():
            page = fetch(INCOME_PATH, {
                "startTime": cursor, "endTime": int(now_ms), "limit": INCOME_LIMIT,
            }) or []
            pages += 1
            _merge_rows(rows, page)
            if len(page) < INCOME_LIMIT:
                covered_to = int(now_ms)
                break
            last = max(int(r.get("time") or 0) for r in page)
            covered_to = last
            if last < cursor:
                break
            cursor = last + 1

    # 2) Первый запуск: свежие страницы назад (чтобы не потерять текущее).
    if first_run:
        end = int(now_ms)
        while pages < max_pages and not gate_check():
            page = fetch(INCOME_PATH, {
                "endTime": end, "limit": INCOME_LIMIT,
            }) or []
            pages += 1
            _merge_rows(rows, page)
            covered_to = int(now_ms)
            if not page:
                covered_from = int(now_ms)
                break
            earliest = min(int(r.get("time") or 0) for r in page)
            covered_from = earliest if covered_from is None else min(covered_from, earliest)
            if len(page) < INCOME_LIMIT:
                break
            end = earliest - 1

    # 3) Остатком бюджета — вглубь до самой ранней entry_time.
    if (pages < max_pages and covered_from is not None
            and int(covered_from) > int(desired)):
        end = int(covered_from) - 1
        while pages < max_pages and end >= int(desired) and not gate_check():
            page = fetch(INCOME_PATH, {
                "endTime": end, "limit": INCOME_LIMIT,
            }) or []
            pages += 1
            _merge_rows(rows, page)
            if not page:
                covered_from = int(desired)
                break
            earliest = min(int(r.get("time") or 0) for r in page)
            covered_from = min(int(covered_from), earliest)
            if len(page) < INCOME_LIMIT:
                covered_from = int(desired)
                break
            end = earliest - 1

    save_income_state(state_path, rows, covered_from, covered_to)
    return rows, pages, pages * INCOME_WEIGHT_PER_PAGE, covered_from, covered_to


def sum_income_for_symbols(rows: list, entry_ms: dict, end_ms: int = None) -> float:
    """Σ REALIZED+COMMISSION+FUNDING по символам цепочек с их entry_time."""
    total = 0.0
    for r in rows:
        if r.get("incomeType") not in INCOME_TYPES:
            continue
        sym = r.get("symbol")
        since = entry_ms.get(sym)
        if since is None:
            continue
        t = int(r.get("time") or 0)
        if t < since or (end_ms is not None and t > end_ms):
            continue
        total += _f(r.get("income"))
    return total


def load_states(pattern: str = STATE_GLOB) -> list:
    """Прочитать state-файлы. Возвращает список dict с добавленным symbol."""
    out = []
    for p in sorted(glob.glob(pattern)):
        try:
            s = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(s, dict):
            continue
        s = dict(s)
        s["symbol"] = os.path.basename(p)[len("state_live_"):-len(".json")].upper()
        out.append(s)
    return out


def _f(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_row(states: list, account: dict, now: datetime = None,
              income_usd: float = None, income_complete: bool = None,
              income_covered_from: int = None) -> dict:
    """Собрать строку CSV из state-файлов и ответа /fapi/v2/account."""
    now = now or datetime.now(timezone.utc)
    positions = {}
    for p in account.get("positions") or []:
        amt = _f(p.get("positionAmt"))
        if abs(amt) < 1e-12:
            continue
        positions[p.get("symbol")] = p

    open_states = [s for s in states if _f(s.get("remaining_qty")) > 0]
    chains = len(open_states)
    depth_ge4 = 0
    sum_notional = 0.0
    sum_unrealized = 0.0
    sum_realized = 0.0

    have_cum = bool(open_states) and all(
        any(k in s for k in CUM_KEYS) for s in open_states)

    for s in open_states:
        sym = s.get("symbol")
        step = int(_f(s.get("reverse_chain_step")))
        depth = step + 1 if s.get("is_reverse") else 1
        if depth >= 4:
            depth_ge4 += 1

        pos = positions.get(sym)
        notional = abs(_f(pos.get("notional"))) if pos else 0.0
        if notional <= 0:
            notional = abs(_f(s.get("remaining_qty")) * _f(s.get("entry_price")))
        sum_notional += notional

        if pos:
            sum_unrealized += _f(pos.get("unrealizedProfit"))

        if have_cum:
            for k in CUM_KEYS:
                if k in s:
                    sum_realized += _f(s.get(k))
                    break
        else:
            sum_realized += _f(s.get("realized_pnl"))

    return {
        "ts_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "chains": chains,
        "chains_depth_ge4": depth_ge4,
        "sum_notional_usd": round(sum_notional, 4),
        "sum_realized_state_usd": round(sum_realized, 4),
        "realized_state_ok": 1 if have_cum else 0,
        "sum_unrealized_usd": round(sum_unrealized, 4),
        "wallet_usd": round(_f(account.get("totalWalletBalance")), 4),
        # Пусто = income не запрашивался/пропущен, а не «ноль».
        "sum_realized_income_usd": "" if income_usd is None else round(income_usd, 4),
        "income_complete": "" if income_complete is None else (1 if income_complete else 0),
        "income_covered_from": (
            "" if income_covered_from is None
            else datetime.fromtimestamp(int(income_covered_from) / 1000, timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ")),
    }


def append_row(row: dict, path: str = CSV_PATH) -> None:
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=HEADER)
        if new:
            w.writeheader()
        w.writerow(row)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--states", default=STATE_GLOB, help="glob state-файлов")
    ap.add_argument("--csv", default=CSV_PATH)
    ap.add_argument("--account-cache", help="JSON ответа /fapi/v2/account (без сети)")
    ap.add_argument("--with-income", action="store_true",
                    help="добавить sum_realized_income_usd (income без symbol)")
    ap.add_argument("--income-cache", help="JSON income-строк (без сети)")
    ap.add_argument("--income-state", default=INCOME_STATE_PATH,
                    help="JSON-кэш income между hourly-запусками")
    ap.add_argument("--income-budget", type=int, default=INCOME_BUDGET_DEFAULT,
                    help="бюджет weight на income (30 = 1 страница, по умолчанию 90)")
    ap.add_argument("--db", default=DB_PATH, help="SQLite с trades (entry_time цикла)")
    args = ap.parse_args()

    states = load_states(args.states)
    if not states:
        print(f"skip: нет state-файлов по {args.states}")
        return 0

    if args.account_cache:
        account = json.load(open(args.account_cache, encoding="utf-8"))
    else:
        if gate_blocked():
            print("skip: gate>=1000 или бан")
            return 0
        account = signed_get(ACCOUNT_PATH)

    income_usd = None
    income_weight = 0
    income_pages = 0
    income_note = ""
    income_complete = None
    income_from = None
    if args.with_income:
        entry_ms = open_chain_entry_ms(states, args.db)
        if not entry_ms:
            income_note = "income skip: нет trades.entry_time"
        elif args.income_cache:
            rows = json.load(open(args.income_cache, encoding="utf-8"))
            if rows:
                income_usd = sum_income_for_symbols(rows, entry_ms)
                income_from = min(int(r.get("time") or 0) for r in rows)
                income_complete = income_from <= min(entry_ms.values())
            else:
                income_complete = False
            income_note = (f"income=cache rows={len(rows)} "
                           f"complete={int(bool(income_complete))}")
        else:
            end_ms = int(time.time() * 1000)
            rows, income_pages, income_weight, income_from, covered_to = fetch_income(
                entry_ms, end_ms, state_path=args.income_state,
                budget=args.income_budget)
            if rows:
                income_usd = sum_income_for_symbols(rows, entry_ms, end_ms)
                income_complete = (
                    income_from is not None
                    and int(income_from) <= min(entry_ms.values())
                    and covered_to is not None
                    and int(covered_to) >= end_ms - 2 * 3600 * 1000)
                income_note = (f"income rows={len(rows)} pages={income_pages} "
                               f"weight={income_weight} "
                               f"complete={int(bool(income_complete))} "
                               f"covered_from={income_from}")
            else:
                income_note = "income skip: gate>=1000/бан или пусто"

    row = build_row(states, account, income_usd=income_usd,
                    income_complete=income_complete,
                    income_covered_from=income_from)
    print(f"weight={0 if args.account_cache else ACCOUNT_WEIGHT}"
          f"{'+' + str(income_weight) if income_weight else ''} "
          f"chains={row['chains']} depth>=4={row['chains_depth_ge4']} "
          f"notional={row['sum_notional_usd']:.2f} "
          f"realized_state={row['sum_realized_state_usd']:+.4f} "
          f"(ok={row['realized_state_ok']}) "
          f"unreal={row['sum_unrealized_usd']:+.4f} "
          f"wallet={row['wallet_usd']:.4f} "
          f"income={row['sum_realized_income_usd']} "
          f"mode={'DRY' if args.dry_run else 'WRITE'}")
    if income_note:
        print(income_note)
    if not args.dry_run:
        append_row(row, args.csv)
        print(f"csv={args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
