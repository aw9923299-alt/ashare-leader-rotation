"""Replay the isolated observer from signed local sessions and verified ETF quotes."""
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import closing
from datetime import date
import json
from math import floor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np

from research.pit import etf_ledger, forward_session as fs, multi_shadow_ledger as legacy
from research.v2 import phase12_indcap as indcap, portfolio_blend
from research.v2.audit import digest, write_json
from research.v2.factors import OpenSessionMomentum, stock_order
from research.v2.frictions import SLIP_TICK, adv_caps
from research.v2.inputs import Market
from research.v2.study import CAPITALS, Study, phase6
from research.v2.unified_book import ANN, ETF, STOCK, Account, Settings
from scripts.fetch_phase9b_macro_xasset import ACTIONS_NAME, BOND, COMPILED, INPUT_MANIFEST, PANEL_NAME
from scripts.run_phase9b_xasset_tr import ROTATION, auction, rank_slots, sleeve_weights

START = "2026-11-23"
CROSS_CODES = ("518880.SH", BOND, "510880.SH")
CROSS_NAMES = dict(zip(CROSS_CODES, ("黄金 ETF", "5 年国债 ETF", "上证红利 ETF")))
DB_NAME = "observer_v12.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS daily(
    day TEXT NOT NULL, route TEXT NOT NULL, capital INTEGER NOT NULL, nav_cents INTEGER NOT NULL,
    cash_cents INTEGER NOT NULL, receivable_cents INTEGER, holdings TEXT NOT NULL,
    PRIMARY KEY(day,route,capital));
CREATE TABLE IF NOT EXISTS fills(
    day TEXT NOT NULL, route TEXT NOT NULL, capital INTEGER NOT NULL, seq INTEGER NOT NULL,
    payload TEXT NOT NULL, PRIMARY KEY(day,route,capital,seq));
CREATE TABLE IF NOT EXISTS sync_status(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets(route TEXT PRIMARY KEY, payload TEXT NOT NULL);
"""
SETTINGS = Settings("E4M", ANN, SLIP_TICK, real=True)


def xasset_snapshot():
    manifest = fs.load(COMPILED / INPUT_MANIFEST)
    assert manifest["status"] == "verified" and set(manifest["eligible_etfs"]) == set(CROSS_CODES)
    for name, sha in manifest["compiled_sha256"].items():
        assert digest(COMPILED / name) == sha, name
    with np.load(COMPILED / PANEL_NAME, allow_pickle=False) as archive:
        all_codes = list(map(str, archive["codes"]))
        codes = [code for code in all_codes if code != "513100.SH"]
        cols = [all_codes.index(code) for code in codes]
        panel = {key: archive[key][:, cols] for key in archive.files if archive[key].ndim == 2}
        panel.update(codes=np.array(codes), dates=archive["dates"])
    actions = fs.load(COMPILED / ACTIONS_NAME)
    return panel, actions


def append_amount(history, days, codes, entries, section):
    amounts = np.zeros((len(days), len(codes)))
    stop = len(days) - len(entries)
    for j, code in enumerate(codes):
        if code in history["codes"]:
            amounts[:stop, j] = history["amount"][-stop:, list(history["codes"]).index(code)]
    columns = {code: j for j, code in enumerate(codes)}
    for i, (_, parts) in enumerate(entries, stop):
        for code, row in parts[section]["rows"].items():
            if row["amount"] is not None:
                amount = float(row["amount"])
                assert np.isfinite(amount) and amount > 0
                amounts[i, columns[code]] = amount
    return amounts


def forward_market(entries):
    baseline = legacy.Snapshot()
    live = legacy.Market(baseline, fs.FREEZE, entries)
    stock, fund, days = live.stock, live.etf, live.days
    upper = np.floor(np.nan_to_num(stock.panel["up_limit"]) * 100 + .5).astype(np.int32)
    lower = np.floor(np.nan_to_num(stock.panel["down_limit"]) * 100 + .5).astype(np.int32)
    stock_history = dict(baseline.stock.panel, codes=baseline.stock.codes)
    stock_adv = adv_caps(dict(is_open=stock.opened, amount=append_amount(
        stock_history, days, stock.codes, entries, "stocks_closing")))
    fund_adv = adv_caps(dict(is_open=fund.opened, amount=append_amount(
        baseline.funds, days, fund.codes, entries, "etf_quotes")))
    return SimpleNamespace(
        stock=stock, etf=fund, days=days, ordinals=[date.fromisoformat(d).toordinal() for d in days],
        week=stock.week, weeks=stock.week_idx, weak=stock.weak, member=live.mask,
        month_end=live.ends, year_start={i for i in live.starts if days[i][:4] != days[i-1][:4]},
        open_ticks=(stock.openmark, np.where(fund.opened, fund.opens, fund.marks)),
        close_ticks=(stock.marks, fund.marks), upper=(upper, fund.upper), lower=(lower, fund.lower),
        buyable=(stock.buyable, fund.opened & (fund.opens < fund.upper)),
        sellable=(stock.sellable, fund.opened & (fund.opens > fund.lower)), adv=(stock_adv, fund_adv),
        names=live.names,
    )


def xasset_tape(base, panel, actions, entries=(), quotes=None):
    """Build the X3 tape over the same sessions, only with fully reconciled sidecar rows."""
    fields = [key for key, value in panel.items() if value.ndim == 2]
    codes = list(map(str, panel["codes"]))
    stop = len(base.days) - len(entries)
    data = {}
    for key in fields:
        prefix = panel[key][-stop:]
        tail = np.zeros((len(entries), len(codes)), dtype=prefix.dtype)
        if prefix.dtype.kind == "f":
            tail.fill(np.nan)
        data[key] = np.concatenate((prefix, tail), axis=0)
    data["codes"] = codes
    relevant = {code: [row for row in actions[code] if base.days[0] <= row["ex_date"] <= base.days[stop-1]]
                for code in codes}
    for i, (day, parts) in enumerate(entries, stop):
        packet = quotes[day]
        prices = parts["etf_quotes"]["rows"] | packet["quotes"]
        for j, code in enumerate(codes):
            row = prices[code]
            data["is_open"][i, j] = row["status"] == "open"
            for key in fields:
                if key in row and row[key] is not None:
                    data[key][i, j] = row[key]
        for event in (*parts["etf_actions"]["events"], *packet["events"]):
            code = event["code"]
            if event["type"] == "cash_dividend":
                relevant[code].append(dict(type="cash", ex_date=day, div_cash=str(event["cash"]),
                                           pay_date=event["pay_date"]))
            else:
                relevant[code].append(dict(type="split", ex_date=day, ratio_numerator=str(event["numerator"]),
                                           ratio_denominator=str(event["denominator"])))
    fund = etf_ledger.Tape(base.days, base.weeks, base.weak, data, relevant)
    return SimpleNamespace(**(vars(base) | dict(
        etf=fund, open_ticks=(base.open_ticks[STOCK], np.where(fund.opened, fund.opens, fund.marks)),
        close_ticks=(base.close_ticks[STOCK], fund.marks), upper=(base.upper[STOCK], fund.upper),
        lower=(base.lower[STOCK], fund.lower), buyable=(base.buyable[STOCK], fund.opened & (fund.opens < fund.upper)),
        sellable=(base.sellable[STOCK], fund.opened & (fund.opens > fund.lower)), adv=(base.adv[STOCK], adv_caps(data)),
    )))


def x3_schedule(market, month_ends):
    fund = market.etf
    momentum = OpenSessionMomentum(fund.adjusted, fund.opened)
    model = ROTATION[2]
    bond = fund.codes.index(BOND)
    columns = tuple(range(len(fund.codes)))
    return {i: sleeve_weights(model, rank_slots(momentum, i, columns, model, bond), False, bond)
            for i in sorted(month_ends)}


def x3_book(market, span, capital, defense, schedule, industry, *, initial_signal=None):
    """Phase 9B X3 keeps its defense half and applies absolute momentum to the ETF half."""
    first, end = bisect_left(market.days, span[0]), bisect_right(market.days, span[1])
    account = Account(capital * 100, SETTINGS, detail=True)
    pending = set(), set()
    chosen, weights = (), {}
    navs, cash, gross, positions, receivables = [], [], [], [], []
    caps = Counter()
    for i in range(first, end):
        prev = i - 1
        old_gross = account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([series[i] for series in market.open_ticks])
        nav = account.cash + sum(account.receivable) + sum(opening)
        cross = i in market.year_start
        if cross:
            account.reset_weights(opening, nav)
        stock_nav, etf_nav = account.sleeve_equity(opening)
        signal = prev if prev in defense else initial_signal if i == first else None
        if signal is not None:
            chosen = indcap.select_defense(defense[signal], account.positions[STOCK], industry, None,
                                           market.close_ticks[STOCK][prev], stock_nav // 3)
        if signal is not None or cross:
            pending[STOCK].update(set(chosen) | account.positions[STOCK].keys())
        if prev in schedule:
            weights = schedule[prev]
        if prev in schedule or cross:
            pending[ETF].update(weights.keys() | account.positions[ETF].keys())
        if any(pending):
            targets = (dict.fromkeys(chosen, max(0, stock_nav) // 3),
                       {code: floor(max(0, etf_nav) * w) for code, w in weights.items()})
            auction(account, market, i, pending, targets, (3, len(weights)), caps)
        account.terminal(market, i, pending[STOCK])
        close = account.holdings([series[i] for series in market.close_ticks])
        nav = account.cash + sum(account.receivable) + sum(close)
        assert account.cash >= 0 and sum(account.sleeve_equity(close)) == nav
        assert account.total_flows + sum(close) - account.stats["dividend_tax_cents"] == nav - account.initial
        navs.append(nav)
        cash.append(account.cash)
        gross.append(account.stats["gross"] - old_gross)
        positions.append(indcap.snapshot(account, market, i))
        receivables.append(sum(account.receivable))
    return dict(first=first, end=end, initial=account.initial, nav=np.asarray(navs), cash=np.asarray(cash),
                daily_gross=np.asarray(gross), positions=positions, receivables=receivables, fills=account.fills)


def position_journal(books, market, capital, names, industry_map):
    daily, fills = [], []
    for route, book in books.items():
        has_positions = "positions" in book
        for j, i in enumerate(range(book["first"], book["end"])):
            nav, cash = int(book["nav"][j]), int(book["cash"][j])
            holdings = book["positions"][j] if has_positions else []
            receivable = book["receivables"][j] if has_positions else None
            if has_positions:
                assert cash + receivable + sum(row["market_value_cents"] for row in holdings) == nav
            rendered = [dict(row, name=names.get(row["code"], row["code"]),
                             industry=industry_map[row["code"]] if row["asset"] == "stock" else None) for row in holdings]
            daily.append((market.days[i], route, capital, nav, cash, receivable, json.dumps(rendered, ensure_ascii=False)))
        seq = Counter()
        for fill in book.get("fills", ()):
            day = fill["day"]
            seq[day] += 1
            fills.append((day, route, capital, seq[day], json.dumps(fill)))
    return daily, fills


def persist(folder, journal, status, targets):
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / DB_NAME
    if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        raise ValueError("观察账本路径必须为独立文件")
    daily, fills = journal
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            for table, values in (("daily", daily), ("fills", fills)):
                if not values:
                    continue
                existing = db.execute(f"SELECT * FROM {table}").fetchall()
                assert set(existing) <= set(values), f"观察账本 {table} 历史发生分歧"
                markers = ",".join("?" for _ in values[0])
                db.executemany(f"INSERT INTO {table} VALUES ({markers})", sorted(set(values) - set(existing)))
            encoded = json.dumps(status, sort_keys=True, ensure_ascii=False)
            db.execute("INSERT INTO sync_status VALUES (1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload "
                       "WHERE sync_status.payload<>excluded.payload", (encoded,))
            db.executemany("INSERT INTO targets VALUES (?,?) ON CONFLICT(route) DO UPDATE SET payload=excluded.payload "
                           "WHERE targets.payload<>excluded.payload",
                           [(key, json.dumps(value, ensure_ascii=False)) for key, value in targets.items()])
    return path


def replay_routes(base, cross, span, defense, attack, schedule, industries, names, *, initial_signal=None):
    journal = [], []
    industry_map = dict(zip(base.stock.codes, industries, strict=True))
    for capital in CAPITALS:
        defense_book = indcap.replay(base, span, capital, SETTINGS, defense, attack, industries,
                                    max_per_industry=1, trace=True, initial_signal=initial_signal)
        rows, fills = position_journal({"E4M_INDCAP1": defense_book}, base, capital, names, industry_map)
        journal[0].extend(rows)
        journal[1].extend(fills)
        if cross:
            xbook = x3_book(cross, span, capital, defense, schedule, industries, initial_signal=initial_signal)
            stop = len(xbook["nav"])
            trimmed = defense_book | {key: defense_book[key][:stop] for key in ("nav", "cash", "daily_gross")}
            trimmed["end"] = xbook["end"]
            blend = portfolio_blend.blend({"E4M": trimmed, "XAsset": xbook},
                                          portfolio_blend.WEIGHTS["BLEND_E4M_XASSET_60_40"], base.days)
            rows, fills = position_journal({"X3_XASSET": xbook, "BLEND_60_40": blend}, cross,
                                           capital, names, industry_map)
            journal[0].extend(rows)
            journal[1].extend(fills)
    return journal


def source_entries(database):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        rows = db.execute("SELECT day,parts FROM sessions WHERE day>=? ORDER BY day", (START,)).fetchall()
    entries = [(day, json.loads(parts)) for day, parts in rows]
    if entries:
        days = [day for day, _ in entries]
        calendar = entries[-1][1]["calendar"]["sessions"]
        # Older consecutive segments can fall outside a rolling calendar window.
        for index, (day, parts) in enumerate(entries):
            known = parts["calendar"]["sessions"]
            if index == 0:
                assert day == START
            expected = known[known.index(day) + 1]
            if index + 1 < len(days):
                assert expected == days[index + 1], "前瞻日包缺少连续交易日"
        assert days[-1] in calendar
    return entries


def refresh(shadow_dir, *, database=None, allow_market_http=False):
    from scripts.collect_xasset_sidecar import read_quotes, synchronize

    folder = shadow_dir / "observer_v12"
    if folder.is_symlink():
        raise ValueError("观察目录必须物理独立")
    folder.mkdir(exist_ok=True, parents=True)
    entries = source_entries(database or shadow_dir / "shadow_v7a.sqlite3")
    panel, actions = xasset_snapshot()
    names = CROSS_NAMES.copy()
    status = dict(latest_session=entries[-1][0] if entries else None, market_http_requests=0,
                  xasset_quotes_as_of=fs.FREEZE, xasset_quotes_status="pending_sidecar_sync")
    if not entries:
        write_json(folder / "status.json", status)
        return status
    base = forward_market(entries)
    names = base.names | names
    industries = indcap.industries_for(fs.ROOT, base.stock.codes)
    defense = {i: stock_order(base.stock, base.member, i, composite=False) for i in base.weeks}
    momentum = OpenSessionMomentum(base.etf.adjusted, base.etf.opened)
    attack = {i: momentum.rank(i, range(len(base.etf.codes)), etf_ledger.Signal(240, 20)) for i in base.month_end}
    prev = len(base.days) - len(entries) - 1
    sync_failure = None
    quote_folder = folder / "xasset_quotes"
    if allow_market_http:
        try:
            synchronize(quote_folder, entries, panel, status)
        except Exception as exc:
            sync_failure = type(exc).__name__
    try:
        quotes = read_quotes(quote_folder, entries)
    except Exception as exc:
        quotes = {}
        sync_failure = type(exc).__name__
    cross = None
    historical = SimpleNamespace(etf=etf_ledger.Tape(
        [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in panel["dates"]],
        (), None, panel, actions))
    schedule = x3_schedule(historical, sorted(historical.etf.month_end)[-1:])
    target_fund = historical.etf
    if quotes:
        count = len(quotes)
        cut_base = forward_market(entries[:count])
        cross = xasset_tape(cut_base, panel, actions, entries[:count], quotes)
        schedule = x3_schedule(cross, cross.month_end)
        target_fund = cross.etf
        status["xasset_quotes_as_of"] = entries[count - 1][0]
        if count == len(entries):
            status["xasset_quotes_status"] = "synced"
    if sync_failure:
        status["sidecar_error"] = sync_failure
    weights = next(reversed(schedule.values()), {})
    targets = [dict(code=target_fund.codes[c], name=names.get(target_fund.codes[c], target_fund.codes[c]),
                    weight_pct=100 * w) for c, w in weights.items()]
    journal = replay_routes(base, cross, (entries[0][0], entries[-1][0]), defense, attack, schedule,
                            industries, names, initial_signal=max(i for i in defense if i <= prev))
    persist(folder, journal, status, {"X3_XASSET": targets})
    write_json(folder / "status.json", status)
    return status


def verify_offline(root):
    phase6.runtime()
    base = Market(root)
    study = Study(base, root)
    panel, actions = xasset_snapshot()
    span = ("2024-09-02", "2024-12-20")
    study.prepare(bisect_right(base.days, span[1]))
    cross = xasset_tape(base, panel, actions)
    schedule = x3_schedule(cross, base.month_end)
    names = {code: row["name"] for code, row in indcap.catalog(root).items()} | CROSS_NAMES
    journal = replay_routes(base, cross, span, study.defense[True], study.attack[True], schedule,
                            indcap.industries_for(root, base.stock.codes), names)
    status = dict(xasset_quotes_as_of=span[1], xasset_quotes_status="synced")
    with TemporaryDirectory() as scratch:
        folder = Path(scratch)
        path = persist(folder, journal, status, {})
        first = digest(path)
        persist(folder, journal, status, {})
        assert digest(path) == first
        with closing(sqlite3.connect(path)) as db:
            sessions = list(db.execute("SELECT route,capital,COUNT(*) FROM daily GROUP BY route,capital"))
            assert len(sessions) == 6 and all(row[2] == 73 for row in sessions), sessions
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    return dict(first=span[0], last=span[1], sessions=73, routes=3, capital_tiers=2, daily_rows=len(journal[0]),
                fills=len(journal[1]), cash_conservation_error_cents=0, max_defense_industry_count=1,
                restart_idempotent=True, stock_issues=base.coverage["stock_issues"],
                etf_issues=base.coverage["etf_issues"])
