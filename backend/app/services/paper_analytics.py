"""Paper ledger performance, FIFO, and aligned execution attribution."""

from collections import defaultdict, deque
from datetime import date
from math import sqrt
from statistics import mean, stdev


SESSIONS_PER_YEAR = 242


def fee_total(leg):
    return leg["commission_cents"] + leg["stamp_cents"] + leg["transfer_fee_cents"]


def ratio(numer, denom):
    return numer / denom if denom else None


def volatility(values):
    return stdev(values) if len(values) >= 2 else None


def changes(values):
    return [b / a - 1 for a, b in zip(values, values[1:]) if a > 0]


def monthly_returns(curve, starting_nav):
    ends = {p["day"][:7]: p["nav_cents"] for p in curve}
    months, prior = [], starting_nav
    for month, nav in ends.items():
        months.append(dict(month=month, return_pct=100 * (nav / prior - 1) if prior else 0))
        prior = nav
    return months


def performance(curve, capital, trades=()):
    n = len(curve)
    values = [p["nav_cents"] for p in curve]
    nav = values[-1] if values else capital
    ret = nav / capital - 1 if capital else 0
    elapsed = (date.fromisoformat(curve[-1]["day"]) - date.fromisoformat(curve[0]["day"])).days if n > 1 else 0
    cagr = 100 * ((nav / capital) ** (365.25 / elapsed) - 1) if elapsed and capital else None
    peak, peak_day = capital, curve[0]["day"] if n else None
    drawdown, dd_start, dd_end = 0., None, None
    for point in curve:
        value, day = point["nav_cents"], point["day"]
        if value >= peak:
            peak, peak_day = value, day
        elif peak and value / peak - 1 < drawdown:
            drawdown, dd_start, dd_end = value / peak - 1, peak_day, day
    daily = changes(values)
    if n and curve[0].get("daily_return") is not None and values[0] != capital and capital:
        daily.insert(0, values[0] / capital - 1)
    annual = sqrt(SESSIONS_PER_YEAR)
    vol = volatility(daily)
    downside = sqrt(mean(min(0., r) ** 2 for r in daily)) if daily else None
    average = mean(values) if values else capital
    fees = sum(map(fee_total, trades))
    slip = sum(f["slippage_cents"] for f in trades)
    turnover = sum(p["turnover_cents"] for p in curve)
    paired = [(p["nav_cents"], p["benchmark_nav_norm"], p["day"]) for p in curve if p["benchmark_nav_norm"]]
    excess, annual_excess, ir = None, None, None
    if len(paired) > 1 and paired[0][0] > 0:
        p0, b0, d0 = paired[0]
        p1, b1, d1 = paired[-1]
        excess = 100 * (p1 / p0 - b1 / b0)
        years = (date.fromisoformat(d1) - date.fromisoformat(d0)).days / 365.25
        annual_excess = 100 * ((p1 / p0) ** (1 / years) - (b1 / b0) ** (1 / years)) if years else None
        excess_returns = [p / a - b / c for (a, c, _), (p, b, _) in zip(paired, paired[1:]) if a > 0]
        excess_vol = volatility(excess_returns)
        ir = annual * mean(excess_returns) / excess_vol if excess_vol else None
    months = monthly_returns(curve, capital)
    return dict(sessions=n, short_sample=n < 20, sample_note="少于 20 个交易日，年化比率对单日波动敏感" if n < 20 else None,
                total_return_pct=100 * ret, cagr_pct=cagr, max_drawdown_pct=100 * drawdown,
                max_drawdown_start_day=dd_start, max_drawdown_end_day=dd_end,
                calmar=ratio(cagr, -100 * drawdown) if cagr is not None else None,
                sharpe=annual * mean(daily) / vol if vol else None,
                sortino=annual * mean(daily) / downside if downside else None,
                annual_volatility_pct=100 * annual * vol if vol is not None else None,
                annual_oneway_turnover_pct=100 * turnover * SESSIONS_PER_YEAR / (2 * average * n) if average and n else 0,
                fee_cents=fees, slippage_cents=slip, fee_initial_pct=100 * fees / capital if capital else 0,
                fee_average_nav_pct=100 * fees / average if average else 0, slippage_initial_pct=100 * slip / capital if capital else 0,
                slippage_average_nav_pct=100 * slip / average if average else 0, cumulative_excess_pct=excess,
                annual_excess_pct=annual_excess, information_ratio=ir,
                daily_win_rate_pct=100 * sum(r > 0 for r in daily) / len(daily) if daily else None,
                monthly_win_rate_pct=100 * sum(m["return_pct"] > 0 for m in months) / len(months) if months else None)


def fifo(trades, held, days):
    lots, pnl, closed, holding = defaultdict(deque), {}, [], []
    session = {day: i for i, day in enumerate(days)}
    values = {p["code"]: p["market_value_cents"] for p in held}
    for fill in trades:
        code, qty, day = fill["code"], fill["shares"], fill["trade_day"]
        row = pnl.setdefault(code, dict(code=code, name=fill["name"], realized_pnl_cents=0))
        if fill["side"] == "BUY":
            lots[code].append((qty, fill["gross_cents"] + fee_total(fill), day))
            continue
        to_sell, proceeds = qty, fill["gross_cents"] - fee_total(fill)
        while to_sell:
            count, cost, purchase = lots[code].popleft()
            matched = min(to_sell, count)
            matched_cost = cost * matched // count
            matched_proceeds = proceeds * matched // to_sell
            gain = matched_proceeds - matched_cost
            row["realized_pnl_cents"] += gain
            closed.append(gain)
            holding.append(session[day] - session[purchase])
            to_sell -= matched
            proceeds -= matched_proceeds
            if count > matched:
                lots[code].appendleft((count - matched, cost - matched_cost, purchase))
    for code, row in pnl.items():
        open_cost = sum(cost for _, cost, _ in lots[code])
        unrealized = values.get(code, 0) - open_cost
        row.update(open_cost_cents=open_cost, unrealized_pnl_cents=unrealized,
                   total_pnl_cents=row["realized_pnl_cents"] + unrealized)
    profits, losses = [r for r in closed if r > 0], [-r for r in closed if r < 0]
    return dict(closed_trades=len(closed), trade_win_rate_pct=100 * len(profits) / len(closed) if closed else None,
                profit_loss_ratio=mean(profits) / mean(losses) if profits and losses else None,
                avg_holding_days=mean(holding) if holding else None), pnl


def tracking(market, model, account, curve, trades):
    from research.v2.frictions import notional
    from .paper_portfolio_service import apply_positions, opening_mark, plan_orders

    paired = [p for p in curve if p["official_model_nav_norm"]]
    result = dict(first_day=paired[0]["day"] if paired else None, last_day=paired[-1]["day"] if paired else None,
                  sessions=len(paired), tracking_error_pct=None, cumulative_gap_bp=None, round_lot_idle_cash_bp=None,
                  extra_slippage_override_bp=None, delay_missed_bp=None, model_basis_residual_bp=None)
    # Price attribution stays visible for forward starts even before the official series overlaps.
    extra = defaultdict(int)
    for f in trades:
        extra[f["trade_day"]] += f["slippage_cents"] - f["standard_slippage_cents"]
    if len(paired) < 2:
        result["extra_slippage_override_bp"] = -1e4 * sum(extra.values()) / account["initial_cash_cents"]
        return result

    first, last = paired[0], paired[-1]
    official = [p["official_model_nav_norm"] for p in paired]
    actual = [p["nav_cents"] for p in paired]
    if not actual[0]:
        return result
    diff = [a - b for a, b in zip(changes(actual), changes(official))]
    vol = volatility(diff)
    official_return = official[-1] / official[0] - 1
    actual_return = actual[-1] / actual[0] - 1
    addback = sum(v for d, v in extra.items() if first["day"] <= d <= last["day"])
    normalized_actual = actual_return + addback / actual[0]
    schedule = {market.opening_day(s): s for s in model.signals if s.day < last["day"]}
    eligible = [s for s in model.signals if (market.opening_day(s) or "9999") <= account["start_day"]]
    if eligible:
        schedule[account["start_day"]] = eligible[-1]
    cash = fractional_cash = account["initial_cash_cents"]
    held, fractional = {}, {}
    standard_nav, fractional_nav = {}, {}
    prior = next((d for d in reversed(market.days) if d < account["start_day"]), account["start_day"])
    for p in curve:
        day = p["day"]
        if day > last["day"]:
            break
        signal = schedule.get(day)
        if signal:
            plan = plan_orders(market, day, signal, held, cash, "l3_2bp", {})
            cash = plan["estimated_cash_after_cents"]
            apply_positions(held, plan["diff_legs"], day)
            # Same opening gates and signals in both books. The fractional book
            # uses frictionless fractional orders, then pays the standard book's costs.
            target = {t.code: t for t in signal.targets}
            codes = fractional.keys() | target.keys()
            marks = {code: opening_mark(market, day, prior, code) / (10 if
                     (target[code].asset_class if code in target else fractional[code][1]) == "etf" else 1)
                     for code in codes}
            opening_equity = fractional_cash + sum(shares * marks[code] for code, (shares, _) in fractional.items())
            orders = []
            for code in sorted(codes):
                old, asset = fractional.get(code, (0., target[code].asset_class if code in target else "stock"))
                bar, mark = market.bar(day, code), marks[code]
                wanted = opening_equity * target[code].weight / mark if code in target and mark else 0
                if bar and bar.opening and wanted != old and (wanted > old and (not bar.upper or bar.opening < bar.upper)
                                                             or wanted < old and (not bar.lower or bar.opening > bar.lower)):
                    orders.append((wanted > old, code, wanted, old, asset))
            for buy, code, wanted, old, asset in sorted(orders):
                mark = marks[code]
                new = min(wanted, old + max(0, fractional_cash) / mark) if buy else wanted
                fractional_cash -= (new - old) * mark
                if new:
                    fractional[code] = new, asset
                else:
                    fractional.pop(code, None)
            fractional_cash -= plan["total_fee_cents"] + plan["total_slippage_cents"]
        standard_nav[day] = cash + sum(notional(market.close(day, code)[0] or 0, pos["shares"], pos["asset_class"] == "etf")
                                       for code, pos in held.items())
        fractional_nav[day] = fractional_cash + sum(shares * (market.close(day, code)[0] or 0) /
                                                     (10 if asset == "etf" else 1)
                                                     for code, (shares, asset) in fractional.items())
        prior = day
    anchored = first["day"], last["day"]
    standard = standard_nav[anchored[1]] / standard_nav[anchored[0]] - 1
    ideal = fractional_nav[anchored[1]] / fractional_nav[anchored[0]] - 1
    return result | dict(tracking_error_pct=100 * sqrt(SESSIONS_PER_YEAR) * vol if vol is not None else None,
                         cumulative_gap_bp=1e4 * (actual_return - official_return),
                         round_lot_idle_cash_bp=1e4 * (standard - ideal),
                         extra_slippage_override_bp=1e4 * (actual_return - normalized_actual),
                         delay_missed_bp=1e4 * (normalized_actual - standard),
                         model_basis_residual_bp=1e4 * (ideal - official_return))
