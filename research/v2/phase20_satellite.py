"""Phase 20 L3 satellite replay and paired portfolio inference."""
from collections import Counter
from itertools import product
from types import SimpleNamespace

import numpy as np

from research.lake.build import ACTIONS, CN300_MANIFEST, CN800_MANIFEST
from research.lake.factors import stock_view
from research.lake.offline import load
from research.pit.pit_backtest_engine import read_rows, statistics
from research.v2.frictions import SLIP_TICK, adv_caps, affordable, clip_order
from research.v2.inputs import StockTape
from research.v2.portfolio_blend import returns, transfer
from research.v2.unified_book import Account, STOCK, Settings
from research.v2.phase20_extremes_resonance import BLOCK, BOTTOM, DRAWS, SELECTORS, SPANS, windows

CAPITALS = (450_000, 2_000_000)
GRID = list(product(BOTTOM[1:], SELECTORS, (20, 30)))
COSTS = ("commission_cents", "stamp_cents", "transfer_fee_cents", "dividend_tax_cents", "slippage_cents")
ORDER_TTL = 5
BOOKS = ("E4M", "THREE_PILLAR_60_40")


def stock_market(conn, repo, paths, pool, end=None):
    key = "PIT300" if pool == "PIT300_ex688" else "PIT800"
    folder = paths[key]
    view, membership = stock_view(pool)
    data = conn.execute(f"""
        SELECT strftime(b.trade_date,'%Y%m%d') AS dates, b.ts_code AS codes, b.open, b.close,
               b.amount, b.pre_close, b.adj_factor, b.up_limit, b.down_limit,
               b.pe_ttm, b.dv_ttm, b.is_open, coalesce(m.in_pool,false) AS is_csi300_pit
        FROM {view} b LEFT JOIN v_cn_equity_index_members m
             ON b.trade_date=m.trade_date AND b.ts_code=m.ts_code AND m.pool=?
        WHERE b.trade_date<=?::DATE ORDER BY b.trade_date,b.ts_code
    """, [membership, end or SPANS["W1"][1]]).fetchnumpy()
    dates,codes = np.unique(data.pop("dates")),np.unique(data.pop("codes"))
    shape = len(dates),len(codes)
    raw = {field:np.ma.filled(values,np.nan).reshape(shape) for field,values in data.items()}
    raw.update(dates=dates,codes=codes)
    index = read_rows(repo / "data/index.csv")
    m300 = load(paths["PIT300"] / CN300_MANIFEST)
    actions = load(paths["PIT300"] / ACTIONS)
    if key == "PIT800":
        m800 = load(folder / CN800_MANIFEST)
        m300["stock_checks"].update(m800["stock_checks"])
        actions.update(load(folder / ACTIONS))
    if end is not None:
        index = index[:len(dates)]
        # Execution tape verifies its supplied calendar and event records.
        from hashlib import sha256
        m300["calendar_sha256"] = sha256("".join(f"{d}\n" for d in raw["dates"]).encode()).hexdigest()
        freeze = end.replace("-", "")
        actions = {code: dict(pack,
                    events=[e for e in pack["events"] if e["ex_date"] <= freeze],
                    delisting=pack["delisting"] if pack["delisting"] and
                              pack["delisting"]["delist_date"].replace("-", "") <= freeze else None,
                    holder_transfers={d: e for d, e in pack["holder_transfers"].items()
                                      if d.replace("-", "") <= freeze})
                   for code, pack in actions.items()}
    raw.update(manifest=m300, corporate_actions=actions)
    stock = StockTape(raw, index)
    st_proxy = None
    if pool == "PIT800":
        ref = raw["pre_close"]
        st_proxy = (ref > 0) & (abs(raw["up_limit"] - ref * 1.05) <= .005001) & (
            abs(raw["down_limit"] - ref * .95) <= .005001)
    return SimpleNamespace(stock=stock, days=stock.days, ordinals=stock.ordinals,
                           etf=SimpleNamespace(events={}), open_ticks=(stock.openmark, None),
                           close_ticks=(stock.marks, None), upper=(stock.upper, None),
                           lower=(stock.lower, None), adv=(adv_caps(raw), None), st_proxy=st_proxy)


def exact_tick(opening, limit, *, sell):
    if sell:
        return max(limit or 1, opening - 1)
    return min(limit or opening + 1, opening + 1)


def replay(market, span, capital, picks, exits, time_limit, industries, *, funnel=None):
    first, end = windows(market.days, span)
    account = Account(capital * 100, Settings("SATELLITE", slip=SLIP_TICK, real=True), detail=False)
    stock = market.stock
    code_index = {c: j for j, c in enumerate(stock.codes)}
    positions = account.positions[STOCK]
    held, sell_orders, buy_orders = {}, {}, {}
    nav, cash, gross, costs, exposure, closes, wins = ([] for _ in range(7))
    prior_totals = np.zeros(2, dtype=np.int64)
    entry_events, held_events = {}, {}

    def closed_lot(c, base, tax):
        profit = account.pnl[STOCK,c] - base - tax
        if funnel is not None:
            event = held_events.pop(c)
            event.update(net_exit_rmb=profit / 100, net_exit_return=profit / event["entry_cents"])
        return profit > 0

    def sell(i, c, quantity):
        pos = positions[c]
        room = pos.shares - pos.locked
        requested = min(quantity, room)
        if requested < pos.shares:
            requested = requested//100*100
        if not stock.sellable[i,c] or not requested:
            account.stats["blocked_sell"] += 1
            return 0, 0
        p = exact_tick(int(stock.openmark[i,c]), int(stock.lower[i,c]), sell=True)
        size, cap = clip_order(requested, p, int(market.adv[STOCK][i,c]), etf=False)
        account.stats["liquidity_cap_hits"] += cap
        if not size:
            return 0, 0
        payments = {payment: payment.deferred_tax_cents for lot in pos.lots for payment in lot.dividends}
        paid_before = account.stats["dividend_tax_cents"]
        account.trade(market, i, STOCK, c, size, p, sell=True)
        tax = account.stats["dividend_tax_cents"] - paid_before + sum(p.deferred_tax_cents-v for p,v in payments.items())
        return size, tax

    for i in range(first, end):
        closed = won = 0
        account.corporate_actions(market, i)
        # Terminal settlements are unavoidable and use the signed v2 delisting mark.
        tax_before = account.stats["dividend_tax_cents"]
        account.terminal(market, i, set())
        terminal_tax = account.stats["dividend_tax_cents"] - tax_before
        for c in tuple(held):
            if c not in positions:
                _, _, base, tax, _ = held.pop(c)
                closed += 1
                won += closed_lot(c, base, tax + terminal_tax)
                sell_orders.pop(c, None)

        opening = stock.openmark[i]
        opening_nav = account.cash + account.receivable[STOCK] + sum(
            int(opening[c]) * p.shares for c, p in positions.items())
        limit = opening_nav//5
        for c in sorted(positions):
            shares = positions[c].shares
            target = sell_orders.get(c)
            trim = max(0, (shares - limit//int(opening[c]))//100*100) if opening[c] else 0
            qty = max(trim, max(0, shares-target) if target is not None else 0)
            if not qty:
                sell_orders.pop(c, None)
                continue
            filled, tax = sell(i, c, qty)
            started, factor_price, base, prior_tax, trend = held[c]
            if c not in positions:
                del held[c]
                closed += 1
                won += closed_lot(c, base, prior_tax + tax)
            else:
                held[c] = started, factor_price, base, prior_tax + tax, trend
            if target is not None and shares-filled <= target:
                sell_orders.pop(c, None)

        counts = Counter(industries.get(stock.codes[c], "") for c in positions)
        for c, expiry in tuple(buy_orders.items()):
            industry = industries.get(stock.codes[c], "")
            if (i > expiry or c in positions or not stock.member[i,c]
                    or market.st_proxy is not None and market.st_proxy[i,c]):
                buy_orders.pop(c)
                continue
            if len(positions) >= 5 or counts[industry] >= 2:
                continue
            if funnel is not None:
                audit = entry_events[c]
                audit["slot"] = True
                if opening[c] > 0:
                    quote = exact_tick(int(opening[c]), int(stock.upper[i,c]), sell=False)
                    audit["funded"] |= bool(affordable(quote, min(limit, account.cash), limit // quote,
                                                        market.days[i], etf=False, transfer=True))
            if not stock.buyable[i,c]:
                account.stats["blocked_buy"] += 1
                continue
            p = exact_tick(int(opening[c]), int(stock.upper[i,c]), sell=False)
            maximum = limit//p
            cap = int(market.adv[STOCK][i,c])
            quantity = affordable(p, min(limit, account.cash), maximum, market.days[i], etf=False, transfer=True)
            size, clipped = clip_order(quantity,p,cap,etf=False)
            account.stats["liquidity_cap_hits"] += clipped
            if size:
                if funnel is not None:
                    audit.update(funded=True, executed=True, entry_cents=size*p)
                    held_events[c] = audit
                held[c] = (i, p/100*stock.panel["adj_factor"][i,c], account.pnl[STOCK,c], 0, False)
                account.trade(market, i, STOCK, c, size, p, sell=False)
                counts[industry] += 1
                buy_orders.pop(c)

        for c, (entered, basis, base, tax, trend) in tuple(held.items()):
            state = int(exits[i,c])
            t1, t2, t3, ma10_under = (bool(state & bit) for bit in (1, 2, 4, 8))
            trend = trend or t3
            held[c] = entered, basis, base, tax, trend
            close = stock.panel["close"][i,c] * stock.panel["adj_factor"][i,c]
            if i-entered+1 >= time_limit or (np.isfinite(close) and close/basis<=.90) or (trend and ma10_under):
                sell_orders[c] = 0
            elif not trend and t1:
                sell_orders[c] = 0
            elif not trend and t2 and c not in sell_orders:
                half = positions[c].shares//200*100
                sell_orders[c] = positions[c].shares - half if half else 0

        for code in picks.get(i, ()):
            c = code_index[code]
            if c not in positions:
                if funnel is not None and c not in buy_orders:
                    entry_events[c] = funnel[i, code] = dict(slot=False, funded=False, executed=False)
                buy_orders.setdefault(c,i+ORDER_TTL)
        assert len(positions) <= 5 and account.cash >= 0
        marked = sum(int(stock.marks[i,c])*p.shares for c,p in positions.items())
        total = account.cash + account.receivable[STOCK] + marked
        nav.append(total)
        cash.append(account.cash)
        exposure.append(marked/total)
        closes.append(closed)
        wins.append(won)
        totals = np.array([account.stats["gross"], sum(account.stats[field] for field in COSTS)])
        traded, friction = totals - prior_totals
        prior_totals = totals
        gross.append(traded)
        costs.append(friction)

    return dict(first=first,end=end,initial=account.initial,nav=np.array(nav),cash=np.array(cash),
                gross=int(sum(gross)),daily_gross=np.array(gross),daily_cost=np.array(costs),
                exposure=np.array(exposure), closes=np.array(closes), wins=np.array(wins), pnl={},idle=None,
                stats=dict(account.stats), costs={k:account.stats[k] for k in COSTS})


def book_window(book, days, span):
    a,b = windows(days,span)
    j,k = a-book["first"],b-book["first"]
    if not 0 <= j < k <= len(book["nav"]):
        raise ValueError(f"Window {span} outside book")
    fields = ("nav","cash","daily_gross","daily_cost","exposure","closes","wins")
    result = {f:book[f][j:k] for f in fields if f in book}
    return dict(result,first=a,end=b,initial=int(book["nav"][j-1]) if j else book["initial"],
                gross=int(result["daily_gross"].sum()),idle=None,pnl={})


def summary(book, days):
    row = statistics(book,days)
    row["nav_end_rmb"] = int(book["nav"][-1])/100
    if "exposure" in book:
        closed = int(book["closes"].sum())
        cost = int(book["daily_cost"].sum())
        row.update(completed_trades=closed, trade_win_pct=100*int(book["wins"].sum())/closed if closed else None,
                   position_use_pct=100*float(book["exposure"].mean()), friction_rmb=cost/100,
                   friction_pct_average_nav=100*cost/float(book["nav"].mean()),
                   friction_pct_gross=100*cost/book["gross"] if book["gross"] else None)
    return {k:(v.item() if isinstance(v,np.generic) else v) for k,v in row.items()}


def is_grid(market, orders, exits, industries):
    rows = []
    for signal, selector, days_limit in GRID:
        book = replay(market, SPANS["IS"], CAPITALS[0], orders[signal,selector], exits, days_limit, industries)
        rows.append(dict(signal=signal,selector=selector,hold_days=days_limit,**summary(book, market.days)))
    return rows


def annual_path(core, sat, days, initial, *, core_weight=.8):
    first = np.asarray(core)
    second = np.asarray(sat)
    weights = np.array([core_weight, 1-core_weight])
    balances = weights * initial
    nav = np.empty(len(days))
    fees = np.zeros(len(days))
    for j, (a,b) in enumerate(zip(first,second,strict=True)):
        if j and days[j][:4] != days[j-1][:4]:
            balances, gross = transfer(balances,weights,.001)
            fees[j] = gross*.001
        balances *= 1+a,1+b
        nav[j] = round(float(balances.sum()))
    return nav, fees


def blend_book(core, sat, days, capital, *, core_weight=.8):
    lo,hi = core["first"],core["end"]
    assert (lo,hi)==(sat["first"],sat["end"])
    nav,fee = annual_path(returns(core),returns(sat),days[lo:hi],capital*100,core_weight=core_weight)
    # Blends are return-path overlays. Turnover and cash use mark-to-market sleeve weights.
    weights = np.array([core_weight, 1-core_weight])
    balances = weights * capital*100
    cash, gross = [], []
    for j,(a,b) in enumerate(zip(returns(core),returns(sat),strict=True)):
        moved=0
        if j and days[lo+j][:4]!=days[lo+j-1][:4]:
            balances,moved=transfer(balances,weights,.001)
        priors = [book["nav"][j-1] if j else book["initial"] for book in (core,sat)]
        gross.append(round(moved + sum(balances[k]*book["daily_gross"][j]/priors[k]
                                      for k,book in enumerate((core,sat)))))
        balances *= 1+a,1+b
        cash.append(round(sum(balances[k]*book["cash"][j]/book["nav"][j]
                              for k,book in enumerate((core,sat)))))
    return dict(first=lo,end=hi,initial=capital*100,nav=nav,cash=np.array(cash),daily_gross=np.array(gross),
                gross=sum(gross),daily_cost=fee,pnl={},idle=None)


def paired_placebo(core, blend, days, seed):
    """Hold the core path fixed, permute adjacent blocks of the paired daily overlay."""
    assert (core["first"],core["end"])==(blend["first"],blend["end"])
    lo,hi = core["first"],core["end"]
    base = returns(core)
    relative = (1+returns(blend))/(1+base)
    initial = blend["initial"]
    observed = summary(blend,days)["calmar"] - summary(core,days)["calmar"]
    control = summary(core,days)["calmar"]
    blocks = [relative[j:j+BLOCK] for j in range(0,len(relative),BLOCK)]
    rng = np.random.default_rng(seed)
    rows = []
    for j in range(DRAWS):
        permuted = np.concatenate([blocks[k] for k in rng.permutation(len(blocks))])
        nav = initial*np.cumprod((1+base)*permuted)
        null = summary(dict(blend,nav=nav),days)["calmar"] - control
        rows.append(dict(draw=j+1, observed_calmar_lift=observed,null_calmar_lift=null))
    p = (1+sum(row["null_calmar_lift"]>=observed-1e-12 for row in rows))/(DRAWS+1)
    return p, [dict(row,p_upper=p,first=days[lo],last=days[hi-1],sessions=hi-lo) for row in rows]


def baseline_context(repo, paths, days, end=None):
    from research.pit.etf_ledger import Signal
    from research.v2.factors import OpenSessionMomentum, stock_order
    from research.v2.inputs import Market
    from research.v2.phase14_books import BASE, join_etfs, macro_schedule
    from research.v2.phase15_three_pillar_observer import MACRO
    from research.v2.unified_book import ANN
    from research.v2.phase13_study import make_settings

    # Market only needs the two verified compiled directories and the tracked index.
    # Pass those paths without copying or linking any signed source into the worktree.
    class SignedRoot:
        def __truediv__(self, name):
            return {"data/pit_csi300/compiled":paths["PIT300"],
                    "data/pit_etf/compiled":paths["ETF5"]}.get(name, repo/name)

    market = Market(SignedRoot())
    assert market.days == days
    mi = market.etf
    momentum = OpenSessionMomentum(mi.adjusted, mi.opened)
    columns = tuple(range(len(mi.codes)))
    spec = Signal(240,20)
    stop = len(days) if end is None else windows(days, (days[0], end))[1]
    attack = {i:momentum.rank(i,columns,spec) for i in sorted(market.month_end) if 0 < i < stop}
    defense = {i:stock_order(market.stock,market.member,i,composite=False) for i in market.weeks if 0 < i < stop}
    from research.v2.phase14_study import load_compiled as load_etf9
    _, panel, events = load_etf9(paths["ETF9"]) if "ETF9" in paths else load_etf9()
    cross = join_etfs(market,panel,events)
    schedule = macro_schedule(cross,MACRO,stop)
    settings = make_settings(BASE,ANN,3)
    catalog = {r["ts_code"]:r["industry_clean"] for r in read_rows(paths["PIT300"]/"pit_universe_catalog.csv")}
    industries = tuple(catalog[c] for c in market.stock.codes)
    return cross, settings, defense, attack, industries, schedule


def baselines(repo, paths, days):
    from research.v2.phase14_books import BASE, macro_replay, defense_replay
    from research.v2.phase14_study import blend
    from research.v2.phase15_three_pillar_observer import MACRO

    cross, settings, defense, attack, industries, schedule = baseline_context(repo, paths, days)
    span=SPANS["W1"]
    def e4m(capital):
        return defense_replay(cross,span,capital,settings,BASE,defense,attack,industries)
    books = {}
    for capital in (*CAPITALS, *(c*4//5 for c in CAPITALS)):
        books["E4M",capital] = e4m(capital)
        leg = capital*3//5
        macro=macro_replay(cross,span,capital-leg,settings,MACRO,schedule)
        books["THREE_PILLAR_60_40",capital] = blend(e4m(leg),macro,days,capital,.60)
    # Match signed historical W1 NAV where the two registered capitals are available.
    anchors = read_rows(repo/"reports/phase14_three_pillar/phase14_pillar_summary.csv")
    names = {BASE:"E4M",f"E4M__{MACRO}__60_40":"THREE_PILLAR_60_40"}
    matched = set()
    for row in anchors:
        key = row["key"]
        if (key in names and row["window"]=="W1" and row["clock"]=="ANN" and row["level"]=="3"
                and int(row["capital"]) in CAPITALS):
            tag = names[key],int(row["capital"])
            book = books[tag]
            if int(book["nav"][-1]) != int(row["final_nav_cents"]):
                raise ValueError(f"Signed W1 NAV differs: {tag} {book['nav'][-1]} vs {row['final_nav_cents']}")
            matched.add(tag)
    if matched != set(product(BOOKS,CAPITALS)):
        raise ValueError(f"Missing signed Phase 14 W1 anchors: {matched}")
    return books
