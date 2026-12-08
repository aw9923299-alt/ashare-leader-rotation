"""Isolated daily observation using the signed Phase 14 replay and blend."""
from bisect import bisect_right
from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from datetime import date
from functools import lru_cache
import gzip
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import numpy as np

from research.pit import forward_session as fs
from research.pit.etf_ledger import Tape
from research.v2.audit import digest, write_json
from research.v2.factors import OpenSessionMomentum, stock_order
from research.v2.phase12_indcap import industries_for
from research.v2.phase12_observer import forward_market, source_entries, xasset_tape
from research.v2.phase13_study import make_settings
from research.v2.phase14_books import BASE, BOND, GNB, GOLD, NASDAQ, ETFMomentum, defense_replay, macro_replay, macro_weights
from research.v2.phase14_study import blend, load_compiled
from research.v2.study import CAPITALS
from research.v2.unified_book import ANN, ETF

FOLDER = "observer_v15"
DB_NAME = "observer_v15.sqlite3"
MACRO = GNB[2]
PRIMARY, LOW_VOL = "THREE_PILLAR_60_40", "THREE_PILLAR_50_50"
MIXES = {PRIMARY: 60, LOW_VOL: 50}
V3 = "THREE_PILLAR_V3"
ROUTES = (PRIMARY, LOW_VOL, MACRO, V3)
V3_LABEL = "V3 并行前瞻观察 · 非现役主账本指令"
RISK_LABEL = "三柱观察盘（前瞻试跑）"
MACRO_CODES = (GOLD, NASDAQ, BOND)
MACRO_NAMES = dict(zip(MACRO_CODES, ("黄金", "纳指100", "5年国债"), strict=True))
NOTICE = "买入前请核对券商 IOPV 溢价率。溢价过高时可比较跟踪同一指数、溢价更低的纳指 ETF。"
TICKET_LABEL = "观察盘试算参考 · 非现役主账本指令"
FRICTION = dict(level="L3", etf_min_slippage_rmb=.001, adv_cap_pct=1, etf_stamp_tax_pct=0,
                etf_transfer_fee_pct=0, etf_dividend_tax_pct=0, annual_transfer_fee_bp_per_side=10)
VERIFY_SPAN = ("2024-09-02", "2024-12-20")
SCHEMA = """
CREATE TABLE IF NOT EXISTS daily (
    day TEXT NOT NULL, route TEXT NOT NULL, capital INTEGER NOT NULL, nav_cents INTEGER NOT NULL,
    cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0), daily_gross_cents INTEGER NOT NULL,
    PRIMARY KEY (day,route,capital));
CREATE TABLE IF NOT EXISTS fills (
    day TEXT NOT NULL, route TEXT NOT NULL, capital INTEGER NOT NULL, leg TEXT NOT NULL, seq INTEGER NOT NULL,
    payload TEXT NOT NULL, PRIMARY KEY (day,route,capital,leg,seq));
CREATE TABLE IF NOT EXISTS costs (
    route TEXT NOT NULL, capital INTEGER NOT NULL, leg TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (route,capital,leg));
CREATE TABLE IF NOT EXISTS metadata (
    id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
"""


def combined_calendar(calendars):
    sessions = set()
    for calendar in calendars:
        if sessions:
            start, end = max(min(sessions), calendar[0]), min(max(sessions), calendar[-1])
            fs.require({d for d in sessions if start <= d <= end} == {d for d in calendar if start <= d <= end},
                       "已提交的交易日历重叠区间不一致")
        sessions.update(calendar)
    return sorted(sessions)


def trade_calendar(database):
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        calendars = [json.loads(row[0]) for row in db.execute(
            "SELECT json_extract(parts,'$.calendar.sessions') FROM sessions WHERE day>? ORDER BY day", (fs.FREEZE,))]
    return combined_calendar(calendars)


def calendar_ends(calendar):
    return [day for day, following in zip(calendar, calendar[1:]) if day[:7] != following[:7]]


def quote_prefix(shadow_dir, calendar, through=None):
    from scripts.collect_xasset_sidecar import CROSS_CODES, baseline_rows, read_quotes

    days = [d for d in calendar if d > fs.FREEZE and (through is None or d <= through)]
    folder = shadow_dir / FOLDER / "xasset_quotes"
    if not days or not (folder / "sessions" / f"{days[0]}.json").is_file():
        return {}
    panel = signed_funds()[1]
    initial = baseline_rows(panel, CROSS_CODES, {NASDAQ: nasdaq_vendor_factor()})
    return read_quotes(folder, days, codes=CROSS_CODES, calendar=calendar, initial=initial)


def nasdaq_vendor_factor():
    """Read the signed terminal vendor factor without replacing the official factor."""
    folder = fs.ROOT / "data/pit_phase9b"
    manifest = fs.load(folder / "compiled/pit_xasset_manifest.json")
    refs = manifest["receipt_sha256"]
    stamp = fs.FREEZE.replace("-", "")
    prefix = f"raw/fund_adj/{NASDAQ}/"
    for name, sha in refs.items():
        if name.startswith(prefix) and f"_{stamp}/" in name:
            path = folder / name
            receipt = fs.load(path)
            fs.require(digest(path) == sha and receipt["result"] == "accepted", "纳指签发回执身份不符")
            raw = path.with_name(path.name.removesuffix(".receipt.json") + ".json.gz").read_bytes()
            body = gzip.decompress(raw)
            fs.require(fs.digest(raw) == receipt["gzip_sha256"] and fs.digest(body) == receipt["stored_body_sha256"],
                       "纳指签发复权原包身份不符")
            data = json.loads(body)["data"]
            rows = [dict(zip(data["fields"], row, strict=True)) for row in data["items"]]
            factor, = (r["adj_factor"] for r in rows if r["trade_date"] == stamp and r["ts_code"] == NASDAQ)
            return factor
    raise ValueError("缺少纳指签发截止日的供应商复权因子")


@lru_cache(maxsize=1)
def signed_funds():
    panel_manifest, panel, actions = load_compiled()
    days = tuple(date.fromisoformat(str(d)).isoformat() for d in panel["dates"])
    tape = Tape(days, (), None, panel, actions)
    return panel_manifest, panel, actions, tape


@lru_cache(maxsize=3)
def anchors(reports_dir, capital=None):
    """Load Phase 14 anchors and the V3 S0 anchors for an explicit capital tier."""
    from research.pit.pit_backtest_engine import read_rows

    folder = reports_dir / "phase14_three_pillar"
    path = folder / "phase14_pillar_summary.csv"
    expected = fs.load(folder / "phase14_manifest.json")["report_sha256"][path.name]
    fs.require(digest(path) == expected, "Phase 14 三柱锚点身份不符")
    keys = {f"E4M__{MACRO}__{mix}_{100-mix}": route for route, mix in MIXES.items()} | {MACRO: MACRO}
    result = {route: {} for route in (*MIXES, MACRO)}
    for row in read_rows(path):
        if (row["key"] in keys and row["window"] in ("W1", "OOS", "STRESS_2018")
                and (row["capital"], row["level"], row["clock"]) == ("450000", "3", "ANN")):
            metrics = ("cagr_pct", "max_dd_pct", "calmar", "top_industry_max_pct", "etf_hit_rate_pct")
            result[keys[row["key"]]][row["window"]] = dict(first=row["first"], last=row["last"],
                sessions=int(row["sessions"]), **{m: round(float(row[m]), 2) if row[m] else None for m in metrics})
    fs.require(all(len(windows) == 3 for windows in result.values()), "Phase 14 三柱历史锚点不完整")
    if capital is None:
        return result
    stress = fs.load(reports_dir / "three_pillar_v3_stress/verdict.json")
    fs.require(stress["market_http_requests"] == 0 and stress["s0_audit"]["daily_cent_matches"] == 4,
               "V3 压测 S0 未通过签发对账")
    signed, = (row["books"][V3] for row in stress["runs"]
               if row["scenario"] == "S0_BASE_L3" and row["capital_rmb"] == capital)
    result[V3] = {
        window: ({key: signed[window][key] for key in ("first", "last", "sessions", "net_return_pct",
                                                        "cagr_pct", "max_dd_pct", "calmar")}
                 | dict(top_industry_max_pct=None, etf_hit_rate_pct=None))
        for window in ("IS", "OOS", "W_Bear")
    }
    return result


def momentum_metrics(momentum, i, col):
    score, vol = momentum.score(i, col), momentum.volatility(i, col)
    return dict(mom_240_ex20_pct=float(100 * score) if np.isfinite(score) else None,
                vol_60d_pct=float(100 * vol) if np.isfinite(vol) else None,
                sharpe_mom=float(score / vol) if np.isfinite(score) and np.isfinite(vol) and vol > 0 else None)


def current_targets(tape, month_ends):
    i = max(month_ends)
    momentum = ETFMomentum(tape.adjusted, tape.opened)
    weights = macro_weights(MACRO, momentum, i, tape.codes)
    return [dict(code=code, name=MACRO_NAMES[code], as_of=tape.days[i], weight_pct=100 * weights.get(col, 0),
                 **momentum_metrics(momentum, i, col)) for code in MACRO_CODES for col in [tape.codes.index(code)]]


def simulate(market, span, defense, attack, industries):
    settings = make_settings(BASE, ANN, 3)
    momentum = ETFMomentum(market.etf.adjusted, market.etf.opened)
    schedule = {i: macro_weights(MACRO, momentum, i, market.etf.codes)
                for i in sorted(market.month_end) if market.days[i] <= span[1]}
    # The observer runs only the signed U1_WEAK_BOND branch. Its alternate
    # research scenarios and research-lake dependencies are unnecessary here.
    bond = market.etf.codes.index(BOND)
    if sum(code in fs.ETF for code in market.etf.codes) != len(fs.ETF):
        raise ValueError("Expected the five signed broad-market ETFs")
    end = bisect_right(market.days, span[1])
    v3_attack = {i: picks for i, picks in attack.items() if i < end}
    books = {}
    for capital in CAPITALS:
        macro = macro_replay(market, span, capital, settings, MACRO, schedule)
        books[MACRO, capital] = (macro, {MACRO: macro})
        for route, mix in MIXES.items():
            size = capital * mix // 100
            attack_leg = defense_replay(market, span, size, settings, BASE, defense, attack, industries)
            macro_leg = macro_replay(market, span, capital - size, settings, MACRO, schedule)
            books[route, capital] = (blend(attack_leg, macro_leg, market.days, capital, mix / 100),
                                     {BASE: attack_leg, MACRO: macro_leg})
        comparison = None

        def record_v3_target(signal, active, primary_picks):
            nonlocal comparison
            v3_picks = (bond,) if active == .5 else primary_picks
            comparison = dict(signal_day=market.days[signal], intended_opening_day=market.days[signal + 1],
                              primary_codes=[market.etf.codes[i] for i in primary_picks],
                              v3_codes=[market.etf.codes[i] for i in v3_picks])
            return v3_picks

        equity_size = capital * MIXES[PRIMARY] // 100
        v3_leg = defense_replay(market, span, equity_size, settings, BASE, defense, v3_attack, industries,
                                attack_override=record_v3_target)
        macro_leg = books[PRIMARY, capital][1][MACRO]
        v3_book = blend(v3_leg, macro_leg, market.days, capital, MIXES[PRIMARY] / 100)
        v3_book["v3_status"] = dict(
            weak_bond_active=any(p["asset"] == "etf" and p["code"] == BOND and p["shares"] > 0
                                 for p in v3_leg["closing_positions"]),
            attack_target_comparison=comparison,
        )
        books[V3, capital] = (v3_book, {"E4M": v3_leg, MACRO: macro_leg})
    return books


def journal_path(shadow_dir, protected_db):
    path = shadow_dir / FOLDER / DB_NAME
    for item in (path.parent, path, *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))):
        fs.require(item.resolve() == item.absolute() and not item.is_symlink(), "观察库路径必须物理独立")
        if item.is_file():
            fs.require(item.stat().st_nlink == 1 and (not protected_db.exists() or not item.samefile(protected_db)),
                       "观察库路径与现役账本重用")
    return path


def persist(path, days, books, status):
    encode = lambda obj: json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False)
    daily, fills, costs = [], [], []
    for (route, capital), (book, legs) in books.items():
        daily.extend((day, route, capital, int(nav), int(cash), int(gross)) for day, nav, cash, gross in zip(
            days[book["first"]:book["end"]], book["nav"], book["cash"], book["daily_gross"], strict=True))
        for name, leg in legs.items():
            costs.append((route, capital, name, encode(leg["costs"])))
            for i, fill in enumerate(leg["fills"]):
                fills.append((fill["day"], route, capital, name, i, encode({k: int(v) if isinstance(v, np.integer)
                                                                            else v for k, v in fill.items()})))
        if route in MIXES or route == V3:
            costs.append((route, capital, route, encode(book["costs"])))
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        fs.require(db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",), "观察库无法启用 WAL")
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            existing = {r[:3]: r[3:] for r in db.execute("SELECT * FROM daily")}
            candidates = {r[:3]: r[3:] for r in daily}
            fs.require(all(candidates.get(key) == value for key, value in existing.items()),
                       "观察盘重放与已入账历史不一致")
            db.executemany("INSERT OR IGNORE INTO daily VALUES(?,?,?,?,?,?)", daily)
            db.executemany("INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?)", fills)
            db.executemany("INSERT INTO costs VALUES(?,?,?,?) ON CONFLICT(route,capital,leg) DO UPDATE "
                           "SET payload=excluded.payload WHERE costs.payload!=excluded.payload", costs)
            db.execute("INSERT INTO metadata VALUES(1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload "
                       "WHERE metadata.payload!=excluded.payload", (encode(status),))


def opening_proxy(cross, opening, covered, packets):
    """Carry the last committed prices and membership into the reference order preview."""
    first, extra = len(cross.days) - len(covered), len(cross.days)
    days = [*cross.days, opening]
    events = defaultdict(list, {i: list(items) for i, items in cross.etf.events.items()})
    for i, (day, parts) in enumerate(covered, first):
        payments = {e["code"]: e["pay_date"] for e in (*parts["etf_actions"]["events"], *packets[day]["events"])
                    if e["type"] == "cash_dividend"}
        events[i] = [(c, kind, value, extra + 1 if pay == extra and
                       payments.get(cross.etf.codes[c], opening) > opening else pay)
                     for c, kind, value, pay in events.get(i, ())]
    etf = SimpleNamespace(**(vars(cross.etf) | dict(events=events)))
    stock = SimpleNamespace(**(vars(cross.stock) | dict(
        session=lambda value: bisect_left(days, date.fromisoformat(value).isoformat()))))
    marks = cross.close_ticks
    opened = (stock.opened[-1], etf.opened[-1])
    return SimpleNamespace(**(vars(cross) | dict(
        days=days, stock=stock, etf=etf, ordinals=[*cross.ordinals, date.fromisoformat(opening).toordinal()],
        member=np.vstack((cross.member, cross.member[-1])),
        year_start=cross.year_start | ({extra} if cross.days[-1][:4] != opening[:4] else set()),
        open_ticks=tuple(np.vstack((array, mark[-1])) for array, mark in zip(cross.open_ticks, marks, strict=True)),
        close_ticks=tuple(np.vstack((mark, mark[-1])) for mark in marks),
        upper=tuple(np.vstack((array, np.zeros_like(array[-1]))) for array in cross.upper),
        lower=tuple(np.vstack((array, np.zeros_like(array[-1]))) for array in cross.lower),
        buyable=tuple(np.vstack((array, gate)) for array, gate in zip(cross.buyable, opened, strict=True)),
        sellable=tuple(np.vstack((array, gate)) for array, gate in zip(cross.sellable, opened, strict=True)),
        adv=tuple(np.vstack((array, array[-1])) for array in cross.adv))))


def reference_tickets(books, calendar, as_of, preview=None):
    index = bisect_right(calendar, as_of)
    opening = calendar[index] if index < len(calendar) else None
    tickets = {}
    v3 = {f"{route}/{capital}": book["v3_status"] | dict(label=V3_LABEL, next_open_attack_target_comparison=None)
          for (route, capital), (book, _) in books.items() if route == V3}
    if opening and preview:
        market, span_start, defense, attack, industries = preview
        projected = simulate(market, (span_start, opening), defense, attack, industries)
        for (route, capital), (book, legs) in projected.items():
            key = f"{route}/{capital}"
            if route == V3:
                target = book["v3_status"]["attack_target_comparison"]
                if target and target["intended_opening_day"] == opening:
                    v3[key]["next_open_attack_target_comparison"] = target
            items = []
            for name, leg in legs.items():
                balances = {r["code"]: r["shares"] for r in books[route, capital][1][name]["closing_positions"]}
                for fill in leg["fills"]:
                    if fill["day"] != opening:
                        continue
                    etf = fill["sleeve"] == ETF
                    tape = market.etf if etf else market.stock
                    code = tape.codes[fill["code"]]
                    before = balances.get(code, 0)
                    change = int(fill["shares"]) * (-1 if fill["sell"] else 1)
                    balances[code] = before + change
                    items.append(dict(code=code, name=MACRO_NAMES.get(code) or market.names.get(code, code),
                                      leg=name, asset="etf" if etf else "stock",
                                      reference_price_rmb=int(fill["price"]) / (1000 if etf else 100),
                                      current_shares=int(before), target_shares=int(before + change), shares_delta=change))
            tickets[key] = items
    return dict(label=TICKET_LABEL, as_of=as_of, opening_day=opening, items=tickets, v3=v3)


def refresh(settings, *, through=None, allow_market_http=False):
    from scripts.collect_xasset_sidecar import synchronize

    path = journal_path(settings.shadow_dir, settings.database)
    folder = path.parent
    entries = source_entries(settings.database)
    calendar = trade_calendar(settings.database)
    last = entries[-1][0] if entries else fs.FREEZE
    target = through or last
    _, panel, actions, baseline = signed_funds()
    status = dict(latest_session=last, market_http_requests=0, friction=FRICTION)
    quotes_dir = folder / "xasset_quotes"
    fs.require(quotes_dir.resolve() == quotes_dir.absolute(), "侧车行情目录必须物理独立")
    if allow_market_http and target > fs.FREEZE:
        try:
            days = [d for d in calendar if fs.FREEZE < d <= target]
            synchronize(quotes_dir, days, panel, status, calendar=calendar,
                        vendor_factors={NASDAQ: nasdaq_vendor_factor()})
        except Exception as exc:
            status["sidecar_error"] = type(exc).__name__
    packets = quote_prefix(settings.shadow_dir, calendar)
    covered = [row for row in entries if row[0] in packets]
    cutoff = next(reversed(packets), fs.FREEZE)
    synced = cutoff >= last and cutoff >= target and bool(covered)
    status.update(xasset_quotes_as_of=cutoff, xasset_quotes_status="synced" if synced else "pending_sidecar_sync")
    books, days, cross, preview = {}, [], None, None
    if covered:
        base = forward_market(covered)
        days = base.days
        cross = xasset_tape(base, panel, actions, covered, packets)
        ends = set(calendar_ends(calendar))
        cross.month_end = set(base.month_end) | {i for i, d in enumerate(days) if d in ends}
        defense = {i: stock_order(base.stock, base.member, i, composite=False) for i in base.weeks}
        momentum = OpenSessionMomentum(base.etf.adjusted, base.etf.opened)
        from research.pit.etf_ledger import Signal
        attack = {i: momentum.rank(i, range(len(base.etf.codes)), Signal(240, 20)) for i in cross.month_end}
        start, end = covered[0][0], covered[-1][0]
        industries = industries_for(fs.ROOT, base.stock.codes)
        books = simulate(cross, (start, end), defense, attack, industries)
        following = bisect_right(calendar, end)
        if synced and end == last and following < len(calendar):
            proxy = opening_proxy(cross, calendar[following], covered, packets)
            preview = proxy, start, defense, attack, industries
    tape, month_ends = (cross.etf, cross.month_end) if cross else (baseline, baseline.month_end)
    allocations = current_targets(tape, month_ends)
    status["macro_allocations"] = allocations
    status["reference"] = reference_tickets(books, calendar, last, preview)
    persist(path, days, books, status)
    write_json(folder / "status.json", status)
    return status
