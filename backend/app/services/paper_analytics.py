"""Paper ledger performance, FIFO, and aligned execution attribution."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from itertools import groupby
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
    months, prior = [], starting_nav
    for month, points in groupby(curve, key=lambda p: p["day"][:7]):
        values = [p["nav_cents"] for p in points]
        monthly_return = 100 * (values[-1] / prior - 1) if prior and None not in values else None
        months.append(dict(month=month, return_pct=monthly_return))
        prior = values[-1]
    return months


def valuation_coverage(curve):
    for status, description in (("unpriceable", "无法估值"), ("stale", "使用旧价暂估")):
        affected = [p for p in curve if p.get("valuation_status") == status
                    or (status == "unpriceable" and p["nav_cents"] is None)]
        if affected:
            first = affected[0]
            reason = f"{len(affected)} 个交易日{description}，首次为 {first['day']}"
            if first.get("valuation_reason"):
                reason += f"（{first['valuation_reason']}）"
            return status, reason
    return ("priced" if any(p.get("valuation_status") != "cash" for p in curve) else "cash"), None


def reference_window(curve, key):
    """Keep interior holes visible when reference data starts late or ends early."""
    available = [i for i, p in enumerate(curve) if p[key]]
    return curve[available[0]:available[-1] + 1] if available else []


def performance(curve, capital, trades=()):
    n = len(curve)
    values = [p["nav_cents"] for p in curve]
    status, reason = valuation_coverage(curve)
    complete = status != "unpriceable" and capital is not None
    nav = values[-1] if values else capital
    ret = 100 * (nav / capital - 1) if complete and capital else None
    elapsed = (date.fromisoformat(curve[-1]["day"]) - date.fromisoformat(curve[0]["day"])).days if n > 1 else 0
    cagr = 100 * ((nav / capital) ** (365.25 / elapsed) - 1) if complete and elapsed and capital else None
    peak, peak_day = capital, curve[0]["day"] if n else None
    drawdown, dd_start, dd_end = 0., None, None
    for point in curve if complete else ():
        value, day = point["nav_cents"], point["day"]
        if value >= peak:
            peak, peak_day = value, day
        elif peak and value / peak - 1 < drawdown:
            drawdown, dd_start, dd_end = value / peak - 1, peak_day, day
    daily = changes(values) if complete else []
    if complete and n and curve[0].get("daily_return") is not None and values[0] != capital and capital:
        daily.insert(0, values[0] / capital - 1)
    annual = sqrt(SESSIONS_PER_YEAR)
    vol = volatility(daily)
    downside = sqrt(mean(min(0., r) ** 2 for r in daily)) if daily else None
    average = (mean(values) if values else capital) if complete else None
    fees = sum(map(fee_total, trades))
    slip = sum(f["slippage_cents"] for f in trades)
    turnover = sum(p["turnover_cents"] for p in curve)
    benchmark_window = reference_window(curve, "benchmark_nav_norm")
    excess, annual_excess, ir = None, None, None
    if (complete and len(benchmark_window) > 1 and benchmark_window[0]["nav_cents"] > 0
            and all(p["benchmark_nav_norm"] for p in benchmark_window)):
        paired = [(p["nav_cents"], p["benchmark_nav_norm"], p["day"]) for p in benchmark_window]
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
                valuation_status=status, valuation_reason=reason,
                total_return_pct=ret, cagr_pct=cagr, max_drawdown_pct=100 * drawdown if complete else None,
                max_drawdown_start_day=dd_start, max_drawdown_end_day=dd_end,
                calmar=ratio(cagr, -100 * drawdown) if cagr is not None else None,
                sharpe=annual * mean(daily) / vol if vol else None,
                sortino=annual * mean(daily) / downside if downside else None,
                annual_volatility_pct=100 * annual * vol if vol is not None else None,
                annual_oneway_turnover_pct=ratio(100 * turnover * SESSIONS_PER_YEAR, 2 * average * n)
                if average is not None and n else (0 if complete and not n else None),
                fee_cents=fees, slippage_cents=slip, fee_initial_pct=ratio(100 * fees, capital),
                fee_average_nav_pct=ratio(100 * fees, average), slippage_initial_pct=ratio(100 * slip, capital),
                slippage_average_nav_pct=ratio(100 * slip, average), cumulative_excess_pct=excess,
                annual_excess_pct=annual_excess, information_ratio=ir,
                daily_win_rate_pct=100 * sum(r > 0 for r in daily) / len(daily) if daily else None,
                monthly_win_rate_pct=100 * sum(m["return_pct"] > 0 for m in months) / len(months)
                if months and all(m["return_pct"] is not None for m in months) else None)


@dataclass
class PaperLot:
    shares: int
    cost: int
    bought: str
    unlock_day: str = ""


def resize_lots(lots, delta, unlock_day):
    total = sum(lot.shares for lot in lots)
    resized = total + delta
    if not total or resized <= 0:
        return []
    result, seen, previous, carry = [], 0, 0, 0
    for lot in lots:
        seen += lot.shares
        through = (2 * seen * resized + total) // (2 * total)
        qty = through - previous
        previous = through
        if not qty:
            carry += lot.cost
            continue
        cost = lot.cost + carry
        carry = 0
        if unlock_day and qty > lot.shares:
            original_cost = cost * lot.shares // qty
            result.append(PaperLot(lot.shares, original_cost, lot.bought, lot.unlock_day))
            result.append(PaperLot(qty - lot.shares, cost - original_cost, lot.bought, max(unlock_day, lot.unlock_day)))
        else:
            result.append(PaperLot(qty, cost, lot.bought, lot.unlock_day))
    result[-1].cost += carry
    return result


def _fifo(trades, days, actions):
    lots, pnl, closed, holding = defaultdict(list), {}, [], []
    session = {day: i for i, day in enumerate(days)}
    entries = [(a["day"], 0, a) for a in actions] + [(f["trade_day"], 1, f) for f in trades]
    for day, kind, fill in sorted(entries, key=lambda entry: entry[:2]):
        if not kind:
            code = fill["code"]
            if fill["action_type"] in {"bonus", "split"}:
                lots[code] = resize_lots(lots[code], fill["shares_delta"], fill["unlock_day"])
            elif fill["action_type"] == "dividend" and code in pnl:
                pnl[code]["realized_pnl_cents"] += fill["cash_delta_cents"]
            continue
        code, qty, day = fill["code"], fill["shares"], fill["trade_day"]
        row = pnl.setdefault(code, dict(code=code, name=fill["name"], realized_pnl_cents=0))
        if fill["side"] == "BUY":
            lots[code].append(PaperLot(qty, fill["gross_cents"] + fee_total(fill), day))
            continue
        to_sell, proceeds = qty, fill["gross_cents"] - fee_total(fill)
        for lot in lots[code]:
            if not to_sell:
                break
            if lot.unlock_day > day and fill.get("reason") != "delist_settlement":
                continue
            matched = min(to_sell, lot.shares)
            matched_cost = lot.cost * matched // lot.shares
            matched_proceeds = proceeds * matched // to_sell
            gain = matched_proceeds - matched_cost
            row["realized_pnl_cents"] += gain
            closed.append(gain)
            holding.append(session[day] - session[lot.bought] if day in session and lot.bought in session
                           else (date.fromisoformat(day) - date.fromisoformat(lot.bought)).days)
            to_sell -= matched
            proceeds -= matched_proceeds
            lot.shares -= matched
            lot.cost -= matched_cost
        lots[code] = [lot for lot in lots[code] if lot.shares]
    return lots, pnl, closed, holding


def fifo_lots(trades, actions):
    return _fifo(trades, (), actions)[0]


def fifo(trades, held, days, actions=()):
    lots, pnl, closed, holding = _fifo(trades, days, actions)
    values = {p["code"]: p["market_value_cents"] for p in held}
    for code, row in pnl.items():
        open_cost = sum(lot.cost for lot in lots[code])
        value = values.get(code) if lots[code] else 0
        unrealized = value - open_cost if value is not None else None
        row.update(open_cost_cents=open_cost, unrealized_pnl_cents=unrealized,
                   total_pnl_cents=row["realized_pnl_cents"] + unrealized if unrealized is not None else None)
    profits, losses = [r for r in closed if r > 0], [-r for r in closed if r < 0]
    return dict(closed_trades=len(closed), trade_win_rate_pct=100 * len(profits) / len(closed) if closed else None,
                profit_loss_ratio=mean(profits) / mean(losses) if profits and losses else None,
                avg_holding_days=mean(holding) if holding else None), pnl


def fractional_orders(market, day, signal, held, cash, prior, *, constituent_required=False,
                      only_codes=None, membership_retries=None):
    from research.v2.frictions import fees
    from .paper_portfolio_service import opening_mark, order_capacity, scoped_codes, slipped

    held = held.copy()
    target = {t.code: t for t in signal.targets if market.delisted.get(t.code, "9999") > day}
    assets = {code: asset for code, (_, asset) in held.items()} | {code: t.asset_class for code, t in target.items()}
    marks = {code: opening_mark(market, day, prior, code, etf=asset == "etf") / (10 if asset == "etf" else 1)
             for code, asset in assets.items()}
    equity = cash + sum(shares * marks[code] for code, (shares, _) in held.items())
    orders = []
    scope = scoped_codes(signal, {code: {"asset_class": asset} for code, asset in assets.items()})
    scope.intersection_update(assets)
    if only_codes is not None:
        scope.intersection_update(only_codes)
    for code in scope:
        old, asset = held.get(code, (0., assets[code]))
        bar, mark = market.bar(day, code), marks[code]
        wanted = equity * target[code].weight / mark if code in target and mark else 0.
        buy = wanted > old
        if buy or (not old and not mark and code in target and target[code].weight > 0):
            reason = market.buy_blocker(day, code, constituent_required=constituent_required, etf=asset == "etf")
            if reason:
                if reason == "membership_unknown" and membership_retries is not None:
                    membership_retries.add(code)
                continue
        if not bar or not bar.opening or wanted == old:
            continue
        limit = bar.upper if buy else bar.lower
        if (limit is not None and (bar.opening >= limit if buy else bar.opening <= limit)) or (not buy and bar.opening == 1):
            continue
        orders.append((buy, -wanted * mark, code, wanted - old, asset, bar.opening, limit))
    for buy, _, code, delta, asset, opening, limit in sorted(orders):
        etf = asset == "etf"
        price = slipped(opening, limit, "BUY" if buy else "SELL", "l3_2bp")
        quantity, _ = order_capacity(abs(delta), price, market.adv_cap(day, code), etf=etf, fractional=True)
        unit = price / (10 if etf else 1)
        if buy:
            low, high = 0, min(int(quantity * unit + .5), cash)
            while low < high:
                mid = (low + high + 1) // 2
                if mid + sum(fees(mid, day, sell=False, etf=etf, transfer=True)) <= cash:
                    low = mid
                else:
                    high = mid - 1
            quantity = min(quantity, low / unit)
        gross = int(quantity * unit + .5)
        if not gross:
            continue
        change = (gross if not buy else -gross) - sum(fees(gross, day, sell=not buy, etf=etf, transfer=True))
        if cash + change < 0:
            continue
        cash += change
        shares = held.get(code, (0., asset))[0] + (quantity if buy else -quantity)
        if shares > 0:
            held[code] = shares, asset
        else:
            held.pop(code, None)
    return cash, held


def tracking(market, model, account, curve, trades):
    from .paper_market import distribution_terms
    from .paper_portfolio_service import (RETRYABLE_BLOCKERS, apply_positions, corporate_changes, marked_value, plan_orders,
                                          starting_signal)

    paired = [p for p in curve if p["official_model_nav_norm"]]
    result = dict(first_day=paired[0]["day"] if paired else None, last_day=paired[-1]["day"] if paired else None,
                  sessions=len(paired), tracking_error_pct=None, cumulative_gap_bp=None, round_lot_idle_cash_bp=None,
                  extra_slippage_override_bp=None, delay_missed_bp=None, model_basis_residual_bp=None)
    # Price attribution stays visible for forward starts even before the official series overlaps.
    extra = defaultdict(int)
    for f in trades:
        extra[f["trade_day"]] += f["slippage_cents"] - f["standard_slippage_cents"]
    if any(p["nav_cents"] is None for p in curve):
        return result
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
    addback = sum(v for d, v in extra.items() if first["day"] < d <= last["day"])
    normalized_actual = actual_return + addback / actual[0]
    schedule = {market.opening_day(s): s for s in model.signals if s.day < last["day"]}
    if initial := starting_signal(market, model, account["start_day"]):
        schedule[account["start_day"]] = initial
    cash = fractional_cash = account["initial_cash_cents"]
    held, fractional = {}, {}
    standard_nav, fractional_nav = {}, {}
    standard_actions, standard_fills = [], []
    pending, retry_codes = None, None
    fractional_pending, fractional_retry = None, None
    prior = next((d for d in reversed(market.days) if d < account["start_day"]), account["start_day"])
    for p in curve:
        day = p["day"]
        if day > last["day"]:
            break
        synthetic = {"id": "tracking", "cash_cents": cash}
        actions, settlements = corporate_changes(synthetic, market, day, held, lambda: (standard_actions, standard_fills))
        standard_actions.extend(actions)
        standard_fills.extend(leg | {"trade_day": day, "reason": "delist_settlement"} for leg in settlements)
        cash = synthetic["cash_cents"]
        for code, (shares, asset) in list(fractional.items()):
            etf = asset == "etf"
            for event in market.events.get(code, ()):
                if event["day"] == day:
                    per_share, factor = distribution_terms(event, etf)
                    fractional_cash += int(shares * float(per_share) * 100 + .5)
                    shares *= float(factor)
            delist = market.delisted.get(code)
            if delist and delist <= day and (price := market.settlement_price(delist, code)):
                fractional_cash += int(price * shares / (10 if etf else 1) + .5)
                fractional.pop(code)
            else:
                fractional[code] = shares, asset
        signal = schedule.get(day)
        if signal:
            pending, retry_codes = signal, None
            fractional_pending, fractional_retry = signal, None
        if pending:
            locked = {code: sum(event["shares_delta"] for event in standard_actions if event["code"] == code
                                and event["unlock_day"] and day < event["unlock_day"]) for code in held}
            plan = plan_orders(market, day, pending, held, cash, "l3_2bp", {}, locked, retry_codes,
                               constituent_required=model.constituent_required)
            cash = plan["estimated_cash_after_cents"]
            apply_positions(held, plan["diff_legs"], day)
            standard_fills.extend(leg | {"trade_day": day} for leg in plan["diff_legs"])
            retry_codes = {b["code"] for b in plan["blockers"] if b["reason"] in RETRYABLE_BLOCKERS | {"missing_quote"}}
            if not retry_codes:
                pending = None
        if fractional_pending:
            missing_membership = set()
            fractional_cash, fractional = fractional_orders(
                market, day, fractional_pending, fractional, fractional_cash, prior,
                constituent_required=model.constituent_required, only_codes=fractional_retry,
                membership_retries=missing_membership)
            fractional_retry = missing_membership
            if not fractional_retry:
                fractional_pending = None
        standard_value, _, _ = marked_value(market, day, held)
        if standard_value is None:
            return result
        standard_nav[day] = cash + standard_value
        fractional_value = fractional_cash
        for code, (shares, asset) in fractional.items():
            price, _ = market.close(day, code, etf=asset == "etf")
            if price is None:
                return result
            fractional_value += shares * price / (10 if asset == "etf" else 1)
        fractional_nav[day] = fractional_value
        prior = day
    anchored = first["day"], last["day"]
    standard = ratio(standard_nav[anchored[1]], standard_nav[anchored[0]])
    ideal = ratio(fractional_nav[anchored[1]], fractional_nav[anchored[0]])
    if standard is None or ideal is None:
        return result
    standard -= 1
    ideal -= 1
    return result | dict(tracking_error_pct=100 * sqrt(SESSIONS_PER_YEAR) * vol if vol is not None else None,
                         cumulative_gap_bp=1e4 * (actual_return - official_return),
                         round_lot_idle_cash_bp=1e4 * (standard - ideal),
                         extra_slippage_override_bp=1e4 * (actual_return - normalized_actual),
                         delay_missed_bp=1e4 * (normalized_actual - standard),
                         model_basis_residual_bp=1e4 * (ideal - official_return))
