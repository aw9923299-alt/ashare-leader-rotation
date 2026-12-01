"""The locked Phase 18B.4 monthly CSI800 rule on admitted forward sessions."""

from bisect import bisect_left
from collections import defaultdict
from datetime import date
from math import floor
from types import SimpleNamespace

import numpy as np

from backend.app.phase19_schemas import Csi800ObserverSnapshot
from research.v2.factors import value_scores_v2
from research.v2.frictions import SLIP_TICK, adv_caps, affordable, execution_price
from research.v2.phase10_factors import Features, StockBook, ivol, ratio, sample_mean
from research.v2.unified_book import targets

RULE = "VD_LV_LT_VETO"
SLOTS, RETAIN, NOMINAL_RMB = 5, 8, 450_000
FIELDS = ("open", "close", "pre_close", "amount", "adj_factor", "pe_ttm", "dv_ttm", "turnover_rate_f",
          "big_net", "up_limit", "down_limit")
FLOW_FIELDS = tuple(f"{side}_{size}_amount" for side in ("buy", "sell") for size in ("sm", "md", "lg", "elg"))


def big_net(components):
    amounts = np.asarray(components, dtype=float)
    good = np.isfinite(amounts).all(axis=0) & (amounts >= 0).all(axis=0)
    total = np.where(good, amounts.sum(axis=0), np.nan)
    return ratio(amounts[2] + amounts[3] - amounts[6] - amounts[7], total)


def zscore(values):
    result = np.full(len(values), np.nan)
    valid = np.isfinite(values)
    x = values[valid]
    if len(x):
        median = np.median(x)
        mad = np.median(abs(x - median))
        if mad > 0:
            x = np.clip(x, median - 4.4478 * mad, median + 4.4478 * mad)
        sigma = x.std()
        result[valid] = (x - x.mean()) / sigma if sigma else 0.
    return result


def signal(i, ids, panel, features):
    _, _, value = value_scores_v2(panel["pe_ttm"][i, ids], panel["dv_ttm"][i, ids])
    recent = slice(max(0, i - 19), i + 1)
    low = ivol(features.returns[i - 59:i + 1, ids], features.index_returns[i - 59:i + 1, None], 45)
    turn = -sample_mean(panel["turnover_rate_f"][recent, ids], 15)
    money = sample_mean(panel["big_net"][recent, ids], 15)
    scores = dict(value_div=zscore(value), ivol=zscore(low), low_turn=zscore(turn))
    composite = sum(scores.values()) / 3
    valid = np.flatnonzero(np.isfinite(composite))
    order = valid[np.argsort(-composite[valid], kind="stable")]
    good = np.flatnonzero(np.isfinite(money))
    tail = good[np.argsort(money[good], kind="stable")[:floor(.15 * len(good))]]
    veto = set(ids[tail]) | set(ids[~np.isfinite(money)])
    traces = {int(ids[j]): dict(composite_score=float(composite[j]),
                               **{k: float(v[j]) for k, v in scores.items()},
                               mf_big_net_20d=float(money[j]) if np.isfinite(money[j]) else None)
              for j in order}
    return tuple(traces), veto, traces


def choose(rank, veto, held, marks, budget):
    retained = (c for c in rank[:RETAIN] if c in held)
    eligible = (c for c in rank if c in held or c not in veto)
    return tuple(c for c in dict.fromkeys((*retained, *eligible)) if 105 * int(marks[c]) <= budget)[:SLOTS]


def build_market(days, bars, members, index, actions):
    codes = sorted({code for month in members.values() for code in month})
    cols = {code: c for c, code in enumerate(codes)}
    arrays = {key: np.full((len(days), len(codes)), np.nan) for key in FIELDS}
    events = defaultdict(dict)
    unsupported = defaultdict(set)
    member = np.zeros((len(days), len(codes)), dtype=bool)
    for i, day in enumerate(days):
        member[i, [cols[code] for code in members.get(day[:7], ())]] = True
        for code, row in bars[day].items():
            if code in cols:
                for key, value in zip(FIELDS, row, strict=True):
                    if value is not None:
                        arrays[key][i, cols[code]] = value
        for code, event in actions.get(day, ()):
            if code in cols:
                if event is None:
                    unsupported[i].add(cols[code])
                else:
                    events[i].setdefault(cols[code], []).append(event)
    opened = np.isfinite(arrays["open"])
    marks = np.zeros(opened.shape, dtype=np.int32)
    op = np.where(opened, np.floor(np.nan_to_num(arrays["open"]) * 100 + .5), 0).astype(np.int32)
    mark = np.zeros(len(codes))
    for i in range(len(days)):
        for c, rows in events[i].items():
            if mark[c]:
                mark[c] = (mark[c] - sum(e["ref_cash"] for e in rows)) / (1 + sum(e["bonus"] for e in rows))
        mark = np.where(opened[i], arrays["close"][i], mark)
        marks[i] = np.floor(mark * 100 + .5)
    ref_ticks = np.nan_to_num(arrays["pre_close"]) * 100
    # The four bulk feeds omit board/risk-status limit data. Use signed limits when seeded,
    # otherwise the widest order is bounded by a conservative 5% main-board envelope.
    band = np.asarray([.20 if code.startswith("30") else .05 for code in codes])
    upper = np.floor(np.where(np.isfinite(arrays["up_limit"]), 100 * arrays["up_limit"], ref_ticks * (1 + band)) + .5)
    lower = np.floor(np.where(np.isfinite(arrays["down_limit"]), 100 * arrays["down_limit"], ref_ticks * (1 - band)) + .5)
    stock = SimpleNamespace(codes=codes, opened=opened, index_close=[index[d] for d in days],
                            panel=arrays, events=events, terminal={}, transfer_records={}, transfer_credit={},
                            session=lambda day: bisect_left(days, date.fromisoformat(day).isoformat()))
    empty = np.empty((len(days), 0), dtype=np.int32)
    monthly = {i for i in range(len(days) - 1) if days[i][:7] != days[i + 1][:7]}
    market = SimpleNamespace(stock=stock, etf=SimpleNamespace(events={}), days=days,
                             ordinals=[date.fromisoformat(day).toordinal() for day in days],
                             open_ticks=(op, empty), close_ticks=(marks, empty), month_end=monthly, member=member,
                             adv=(adv_caps(dict(is_open=opened, amount=arrays["amount"])), empty),
                             buyable=(opened & (ref_ticks > 0) & (op < upper), empty),
                             sellable=(opened & (ref_ticks > 0) & (op > lower), empty),
                             upper=(upper, empty), lower=(lower, empty))
    return market, unsupported


def benchmarks(series, anchor):
    known = [(d, value) for d, value in sorted(series.items()) if value]
    base = next((value for d, value in reversed(known) if d <= anchor), known[0][1] if known else None)
    return {d: value / base for d, value in series.items() if value} if base else {}


def observe(days, bars, members, index, actions, e4m, etf, inception):
    market, unsupported = build_market(days, bars, members, index, actions)
    tape = market.stock
    first = bisect_left(days, inception)
    if not 64 <= first < len(days) or not tape.codes:
        return Csi800ObserverSnapshot(status="awaiting_first_snapshot")
    book = StockBook(market, (inception, days[-1]), NOMINAL_RMB, 3, detail=True)
    features = Features(tape)
    closing = market.close_ticks[0]
    factors = tape.panel["adj_factor"]
    e4m, etf = (benchmarks(series, days[first - 1]) for series in (e4m, etf))
    holdings, cost, ranked, metrics, pending = {}, {}, (), {}, set()
    last_factor = np.full(len(tape.codes), np.nan)
    for row in factors[:first]:
        last_factor = np.where(np.isfinite(row), row, last_factor)
    plan, recent, nav_series = {}, [], []
    peak, max_dd, waiting = 1., 0., None
    for i in range(first, book.end):
        day, prev = days[i], days[i - 1]
        for c in book.positions:
            old_factor, new_factor = last_factor[c], factors[i, c]
            new_ref = tape.panel["pre_close"][i, c]
            changing = ((np.isfinite(old_factor) and np.isfinite(new_factor) and abs(new_factor - old_factor) > 1e-9)
                        or (tape.opened[i, c] and closing[i - 1, c] and abs(new_ref * 100 - closing[i - 1, c]) > 1.01))
            if c in unsupported[i] or (changing and c not in tape.events[i]):
                waiting = day
                break
        if waiting:
            break
        last_factor = np.where(np.isfinite(factors[i]), factors[i], last_factor)
        rebalance = prev[:7] != day[:7]
        if rebalance:
            ids = np.flatnonzero(market.member[i - 1] & tape.opened[i - 1])
            if not len(ids) or day[:7] not in members:
                waiting = day
                break
            rank, veto, scores = signal(i - 1, ids, tape.panel, features)
            if not rank:
                waiting = day
                break
            budget = (book.nav[-1] if book.nav else book.account.initial) // SLOTS
            ranked = choose(rank, veto, book.positions, closing[i - 1], budget)
            metrics = scores
            plan = {}
            for c in ranked:
                price = execution_price(int(closing[i - 1, c]), None, sell=False, mode=SLIP_TICK)
                plan[c] = budget, affordable(price, budget, budget // price, prev, etf=False, transfer=True)
            pending = set(ranked) | book.positions.keys()
            recent.append(dict(signal_date=prev, trade_date=day, targets=[tape.codes[c] for c in ranked],
                               buys=[], sells=[]))
        book.begin(i)
        shares = {c: pos.shares for c, pos in book.positions.items()}
        start_fill = len(book.account.fills)
        if pending:
            targets(book.account, market, i, (pending, set()), (ranked, ()),
                    (book.equity(i, close=False), 0), (SLOTS, 1), plan)
        book.finish(i, pending)
        for fill in book.account.fills[start_fill:]:
            c, quantity = fill["code"], fill["shares"]
            if fill["sell"]:
                cost[c] *= (shares[c] - quantity) / shares[c]
                shares[c] -= quantity
            else:
                if not shares.get(c):
                    holdings[c] = day
                shares[c] = shares.get(c, 0) + quantity
                cost[c] = cost.get(c, 0) + fill["gross_cents"]
            if recent:
                filled = recent[-1]["sells" if fill["sell"] else "buys"]
                if tape.codes[c] not in filled:
                    filled.append(tape.codes[c])
        nav = book.nav[-1] / book.account.initial
        peak = max(peak, nav)
        max_dd = min(max_dd, 100 * (nav / peak - 1))
        nav_series.append(dict(trade_date=day, nav=nav, e4m_nav=e4m.get(day), csi500_etf_nav=etf.get(day)))
    if not nav_series:
        return Csi800ObserverSnapshot(status="awaiting_evidence" if waiting else "awaiting_first_snapshot")
    last = nav_series[-1]
    j = first + len(nav_series) - 1
    positions = []
    for c, pos in sorted(book.positions.items()):
        pnl = 100 * (int(closing[j, c]) * pos.shares / cost[c] - 1) if cost.get(c) else None
        positions.append(dict(symbol=tape.codes[c], shares=pos.shares, selected_on=holdings[c], **metrics.get(c, {}),
                              virtual_pnl_pct=pnl))
    return Csi800ObserverSnapshot(
        status="awaiting_evidence" if waiting else "ok", as_of=last["trade_date"],
        last_rebalance_date=recent[-1]["trade_date"] if recent else None, nav=last["nav"],
        cum_return_pct=100 * (last["nav"] - 1), max_dd_pct=max_dd,
        e4m_cum_return_pct=None if last["e4m_nav"] is None else 100 * (last["e4m_nav"] - 1),
        csi500_etf_cum_return_pct=None if last["csi500_etf_nav"] is None else 100 * (last["csi500_etf_nav"] - 1),
        holdings=positions, recent_rebalances=recent[-6:][::-1], nav_series=nav_series)
