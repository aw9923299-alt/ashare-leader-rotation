"""Matched PR #28 L3 ablations on authenticated, session-aligned input tapes."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict
from hashlib import sha256

import numpy as np

from core.factor_court import cross_section
from research.v2.factors import value_scores_v2
from research.v2.frictions import CashInterest, notional
from research.v2.phase14_books import BASE, BOND, Trace, credit, defense_replay, select
from research.v2.phase25_arena import arena_replay, tail_preserving_horizon_returns
from research.v2.phase25a_zero_http_audit import DRAWS, adjust_family, paired_effect
from research.v2.phase10_factors import StockBook
from research.v2.pr28_roe_erp_fractal import (CAPITAL, OOS, SEED, AdjustedTape, ExitRound, MacroLog,
                                              attack_budget, canonical, erp_at, open_ranks, quality_frame)
from research.v2.unified_book import Account, ANN, CONT, ETF, STOCK, budgets
from scripts.run_phase9b_xasset_tr import auction


ARMS = ("ma60", "chandelier", "fractal")
BASES = ("A_ValueDiv", "C1_M200", "C2_signed_MA60")
PRIMARY_PAIRS = (("A_Q_increment", "A_ValueDiv_matched", "A_ValueDiv_plus_Q"),
                 ("C1_unlock_vs_bond", "C1_bond", "C1_ERP"),
                 ("C2_fractal_vs_ma60", "C2_ma60", "C2_fractal"))


def ledger_identity(book):
    columns = ("nav", "cash", "daily_gross")
    parts = {c: sha256(canonical([int(x) for x in book[c]])).hexdigest() for c in columns}
    parts["fills"] = sha256(canonical(book["fills"])).hexdigest()
    parts["sessions"] = len(book["nav"])
    return parts


def macro_tape(days, closes, pe, yields):
    log = MacroLog()
    pe_by_day, yields_by_day = (group_rows(rows, "day") for rows in (pe, yields))
    issues = defaultdict(Counter)
    for day, close in zip(days, closes, strict=True):
        premium, gaps = erp_at(day, pe_by_day.get(day, ()), yields_by_day.get(day, ()))
        log.step(day, close, premium)
        for source, reasons in gaps.items():
            issues[source].update(reasons or ("admitted",))
    return log, issues


def group_rows(rows, field):
    groups = defaultdict(list)
    for row in rows:
        groups[getattr(row, field)].append(row)
    return groups


def c1_replay(context, span, log, *, unlock):
    """The two new arms use exactly the same full attack budget and signal clock."""
    market, settings, defense, attack, industries, _ = context
    if settings.clock not in (ANN, CONT):
        raise ValueError("Unknown signed E4M clock")
    first, end = bisect_left(market.days, span[0]), bisect_right(market.days, span[1])
    bond = market.etf.codes.index(BOND)
    account = Account(CAPITAL * 100, settings, detail=True)
    trace = Trace(market, first, end, industries)
    interest = CashInterest(settings.cash_yield)
    pending, cap_hits = (set(), set()), Counter()
    allocation, scheduled, basket, stocks, allocation_log = None, (), (), (), []
    # Pre-window daily state is retained and sampled the same way as in-window state.
    for j in reversed(market.weeks[:bisect_left(market.weeks,first)]):
        if log.rows[j]["executable"]:
            allocation = log.rows[j]["state" if unlock else "m200"]
            break
    for i in range(first, end):
        prev = i - 1
        day, yesterday = market.days[i], market.days[prev]
        weekly = bool(market.week[prev])
        monthly = prev in attack
        cash, gross = account.cash, account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([q[i] for q in market.open_ticks])
        nav = account.cash + sum(account.receivable) + sum(opening)
        cross = (weekly or monthly) if settings.clock == CONT else i in market.year_start
        if cross:
            account.reset_weights(opening, nav)
        stock_budget, full_attack = budgets(settings, nav, account.sleeve_equity(opening), 1.)
        if prev in defense:
            stocks = select(defense[prev], account.positions[STOCK], market.close_ticks[STOCK][prev],
                            stock_budget // 3, industries, BASE)
            held = account.positions[STOCK]
            band = settings.clock == CONT and abs(opening[STOCK] - stock_budget) < .02 * nav
            pending[STOCK].update(set(stocks).symmetric_difference(held) if band else set(stocks) | held.keys())
        if cross and settings.clock == ANN:
            pending[STOCK].update(set(stocks) | account.positions[STOCK].keys())
        if monthly:
            scheduled = tuple(c for c in attack[prev] if c != bond)
        row = log.rows[prev]
        refresh = (weekly or monthly or cross) and row["executable"]
        if weekly and row["executable"]:
            allocation = row["state"] if unlock else row["m200"]
        if refresh and allocation is not None:
            basket = scheduled
            pending[ETF].update(set(basket) | {bond} | account.positions[ETF].keys())
        buy_stock = dict.fromkeys(stocks, stock_budget // 3)
        buy_etf = {}
        if allocation is not None:
            equity, defensive = attack_budget(allocation, full_attack)
            if basket and equity:
                base, remainder = divmod(equity, len(basket))
                buy_etf.update((c, base + (k < remainder)) for k, c in enumerate(basket))
            if defensive:
                buy_etf[bond] = defensive
            if refresh:
                allocation_log.append(dict(signal_date=yesterday, effective_from=day, state=allocation,
                                           full_attack_cents=full_attack, equity_cents=equity,
                                           bond_cents=defensive, equity_budget_without_basket=equity if not basket else 0))
        if any(pending):
            auction(account, market, i, pending, (buy_stock, buy_etf), (3,len(buy_etf)), cap_hits)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        credit(account, interest.accrue(elapsed, cash, account.cash, month_end=i in market.month_end))
        account.terminal(market, i, pending[STOCK])
        nav = trace.close(account, i, gross)
        trace.capacity(i, cap_hits)
        if refresh and allocation_log:
            holdings = account.positions[ETF]
            last = allocation_log[-1]
            if last["effective_from"] == day:
                last["realized_close_cents"] = {market.etf.codes[c]: notional(
                    int(market.close_ticks[ETF][i,c]), pos.shares, True) for c, pos in holdings.items()}
                last["nav_cents"] = nav
    return trace.finish(account, cap_hits, {}) | {"allocations": allocation_log}


def a_books(market, span, files, end):
    code_index = dict(zip(market.stock.codes, range(len(market.stock.codes))))
    statements = group_rows((*files["income"], *files["equity"]), "code")
    history = group_rows(files["industry"], "code")
    scores = {key:{} for key in ("ttm", "change", "composite", "valuediv", "valuediv_matched", "valuediv_plus_q",
                                 "report_rc_matched","report_rc_plus_q")}
    periods = []
    for i in sorted(market.month_end):
        if not 0 < i < end:
            continue
        day = market.days[i]
        names = np.flatnonzero(market.member[i] & market.stock.opened[i])
        frame = quality_frame(day, (market.stock.codes[c] for c in names), statements, history)
        previous_basic = np.flatnonzero(market.member[i] & market.stock.opened[i] & market.stock.basic[i-1])
        panel = market.stock.panel
        signed = value_scores_v2(panel["pe_ttm"][i-1,previous_basic],panel["dv_ttm"][i-1,previous_basic])[2]
        values = {market.stock.codes[c]:float(score) for c, score in zip(previous_basic,signed,strict=True)
                  if np.isfinite(score)}
        consensus = files.get("report_rc", {}).get(day, {})
        periods.append(dict(day=day, coverage=frame["coverage"], missing=frame["missing"]))
        common = [c for c, value in frame["composite"].items() if value is not None]
        for field in ("ttm", "change", "composite"):
            scores[field][i] = {code_index[c]:frame[field][c] for c in common}
        scores["valuediv"][i] = {code_index[c]:v for c,v in values.items() if c in frame["rows"] and np.isfinite(v)}
        for key, baseline in (("valuediv", values), ("report_rc", consensus)):
            group = {c:baseline[c] for c in common if c in baseline and np.isfinite(baseline[c])}
            base = open_ranks(group)
            scores[key+"_matched"][i] = {code_index[c]:s for c,s in base.items()}
            scores[key+"_plus_q"][i] = {code_index[c]:(s+frame["composite"][c])/2 for c,s in base.items()}
        target_end = min(end, len(market.days))
        if i + 1 < target_end:
            for horizon in (20,60):
                labels = tail_preserving_horizon_returns(market.stock, i+1, horizon, end=target_end).returns
                by_industry = defaultdict(list)
                for c in common:
                    by_industry[frame["sectors"][c]].append(c)
                periods[-1][f"industry_ic_{horizon}"] = {
                    k: cross_section(np.array([frame["composite"][c] for c in group]),
                                     np.array([labels[code_index[c]] for c in group]))["ic"]
                    for k,group in sorted(by_industry.items())}

    tags = ("A_TTM","A_change","A_Q","A_ValueDiv","A_ValueDiv_matched","A_ValueDiv_plus_Q",
            "A_report_rc_matched","A_report_rc_plus_Q")
    books = {name:arena_replay(market, span, CAPITAL, score)
             for name, score in zip(tags, scores.values(), strict=True)
             if any(score.values())}
    return books, periods


def geometry_tapes(market, codes, end, *, diagnostics=None):
    tape = market.stock
    p = tape.panel
    terminal = {c:i for i, codes in tape.terminal.items() for c in codes}
    result = {}
    for c in sorted(codes):
        state = AdjustedTape()
        rows, before, events = [], [], []
        regimes = Counter()
        for i, day in enumerate(market.days[:end]):
            before.append(state.atr if state.gap is None else None)
            if tape.opened[i,c]:
                record = state.step(day, "open", *(float(p[field][i,c]) for field in ("high","low","close","adj_factor")))
            elif p["is_full_suspended"][i,c]:
                record = state.step(day, "suspended")
            elif p.get("is_inferred_suspended") is not None and p["is_inferred_suspended"][i,c]:
                record = state.step(day, "gap")
            elif market.member[i,c] or state.prev is not None and i <= terminal.get(c, end):
                record = state.step(day, "gap")
            else:
                record = state.step(day, "not_listed")
            rows.append(record)
            if record.event:
                events.append(record.event)
            if diagnostics is not None and record.status == "open":
                regimes[state.structure.diagnostic(record.close)["state"]] += 1
        result[c] = (rows, before, events)
        if diagnostics is not None:
            diagnostics[tape.codes[c]] = dict(
                raw_events=[asdict(p) | {"event_id":p.event_id} for p in events],
                effective_events=[asdict(e) | {"event_id":e.pivot.event_id} for e in state.structure.events],
                diagnostic_sessions=regimes, first_gap=state.gap)
    return result


def round_from_fill(market, i, c, price, tapes, arm):
    _, before, _ = tapes[c]
    scale = float(market.stock.panel["adj_factor"][i,c])
    return ExitRound(market.days[i], price, scale, before[i], arm=arm)


def round_sell(book, i, c, round_):
    market, account = book.market, book.account
    pos = book.positions[c]
    fill = round_.sell(market.days[i], pos.shares-pos.locked, int(market.open_ticks[STOCK][i,c]),
                       int(market.lower[STOCK][i,c]), int(market.adv[STOCK][i,c]),
                       opened=bool(market.stock.opened[i,c]))
    if fill is not None:
        account.stats["liquidity_cap_hits"] += fill.clipped
        account.trade(market, i, STOCK, c, fill.shares, fill.price, sell=True)
    return fill


def round_close(book, i, c, round_, tapes, exits):
    row = tapes[c][0][i]
    return round_.close(book.market.days[i], row.close, row.atr, tapes[c][2], row.high,
                        signed_exit=c in exits.get(i, ()))


def c2_replay(market, span, tapes, entries, exits, arm, *, slots, retain):
    """Independent accounts. Only signed candidate selection and entry rules are shared."""
    book = StockBook(market, span, CAPITAL, 3, detail=True)
    account = book.account
    pending, chosen, live = set(), (), {}
    audit, daily_holdings = [], []
    cap_hits = Counter()
    for i in range(book.first, book.end):
        day = market.days[i]
        book.begin(i)
        stopped = {c for c, round_ in live.items() if round_.triggered_at}
        for c in sorted(stopped & book.positions.keys()):
            round_ = live[c]
            fill = round_sell(book, i, c, round_)
            free = book.positions[c].shares-book.positions[c].locked if c in book.positions else 0
            if fill:
                reason = "partial" if c in book.positions else "filled"
            elif not free:
                reason = "locked_shares"
            elif not market.stock.opened[i,c]:
                reason = "suspended_or_missing"
            elif not market.sellable[STOCK][i,c]:
                reason = "limit_down"
            else:
                reason = "adv_no_lot"
            audit.append(dict(code=market.stock.codes[c], day=day, trigger=round_.triggered_at,
                              filled=fill.shares if fill else 0, price=fill.price if fill else None,
                              remaining=book.positions[c].shares if c in book.positions else 0, reason=reason))
        for c in live.keys() - book.positions.keys():
            del live[c]
        pending.difference_update(stopped)
        if i-1 in entries:
            order = [c for c in entries[i-1] if c not in stopped and c in tapes
                     and tapes[c][1][i] is not None
                     and np.isfinite(market.stock.panel["adj_factor"][i,c])
                     and market.stock.panel["adj_factor"][i,c] > 0]
            limited_market = book.nav[-1] if book.nav else account.initial
            chosen = select(order, book.positions, market.close_ticks[STOCK][i-1], limited_market//slots,
                            (), None, slot_policy=(slots,retain))
            pending.update((set(chosen) | book.positions.keys()) - stopped)
        buy = dict.fromkeys(chosen, book.equity(i, close=False)//slots)
        deferred = {c for c in pending & buy.keys() if c not in book.positions
                    and (tapes[c][1][i] is None or not np.isfinite(market.stock.panel["adj_factor"][i,c])
                         or market.stock.panel["adj_factor"][i,c] <= 0)}
        fill_start = len(account.fills)
        pending.difference_update(deferred)
        auction(account, market, i, (pending,set()), (buy, {}), (slots,0), cap_hits)
        pending.update(deferred)
        for fill in account.fills[fill_start:]:
            if not fill["sell"] and fill["code"] not in live:
                live[fill["code"]] = round_from_fill(market, i, fill["code"], fill["price"], tapes, arm)
        book.finish(i, pending)
        for c in live.keys() - book.positions.keys():
            del live[c]
        for c, round_ in live.items():
            if not round_.triggered_at and round_close(book, i, c, round_, tapes, exits):
                chosen = tuple(k for k in chosen if k != c)
                pending.discard(c)
        daily_holdings.append({market.stock.codes[c]:pos.shares for c,pos in sorted(book.positions.items())})
    account.stats["liquidity_cap_hits"] += sum(cap_hits.values())
    return book.result() | {"exit_attempts":audit,"daily_holdings":daily_holdings}


def shadow_exits(market, span, tapes, frozen_entries, exits):
    index = {day:i for i,day in enumerate(market.days)}
    code_index = {code:c for c,code in enumerate(market.stock.codes)}
    result = []
    for entry in frozen_entries:
        i, c = index[entry["day"]], code_index[entry["code"]]
        if not span[0] <= entry["day"] <= span[1] or tapes[c][1][i] is None:
            continue
        for arm in ARMS:
            book = StockBook(market, (entry["day"],span[1]), CAPITAL, 3, detail=True)
            round_ = round_from_fill(market,i,c,entry["price"],tapes,arm)
            consumed, terminal = [], None
            for j in range(i,book.end):
                book.begin(j)
                if j == i:
                    book.account.trade(market,j,STOCK,c,entry["shares"],entry["price"],sell=False)
                else:
                    fill = round_sell(book,j,c,round_)
                    if fill:
                        consumed.append((fill.day,fill.price,fill.shares))
                book.finish(j,set())
                if c not in book.positions:
                    terminal = market.days[j]
                    break
                round_close(book,j,c,round_,tapes,exits)
            realized = sum(n for _,_,n in consumed)
            result.append(dict(entry=entry,arm=arm,trigger=round_.triggered_at,execution=consumed,
                               shares_sold=realized, remaining=book.positions[c].shares if c in book.positions else 0,
                               end=terminal or market.days[book.end-1], right_censored=terminal is None,
                               net_cents=book.nav[-1]-book.account.initial))
    return result


def oos_window(book, days):
    first = bisect_left(days, OOS[0])
    end = bisect_right(days,OOS[1])
    j = first - book["first"]
    if j <= 0 or book["end"] != end:
        raise ValueError("OOS requires one continuous IS-to-OOS account and the registered final session")
    return dict(nav=book["nav"][j:], initial=book["nav"][j-1], first=first,end=end)


def paired_verdict(books, days):
    tests = []
    for seed, (name, reference, candidate) in enumerate(PRIMARY_PAIRS, SEED):
        try:
            test = paired_effect(oos_window(books[reference],days),oos_window(books[candidate],days),days,seed,
                                 m=len(PRIMARY_PAIRS))
        except (KeyError,ValueError) as exc:
            test = {m:dict(delta=None,p_upper=None) for m in ("net","calmar")} | {"unavailable":str(exc), "draws":DRAWS}
        tests.append(dict(name=name, seed=seed, **test))
    invalid = [row[m] for row in tests for m in ("net","calmar") if row[m]["p_upper"] is None]
    for test in invalid:
        test["p_upper"] = 1.
    adjust_family(tests)
    for test in invalid:
        test.update(p_upper=None, holm_p=None)
    return tests

