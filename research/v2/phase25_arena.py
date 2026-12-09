"""Point-in-time labels, rolling Ridge, and matched L3 stock execution."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json

import numpy as np

from core.factor_court import midranks
from research.v2.eligibility import execution_buy_blockers, membership_row
from research.v2.frictions import SLIP_TICK, affordable, execution_price, fees
from research.v2.phase10_factors import Features, StockBook, ratio
from research.v2.unified_book import STOCK, targets

EXISTING = ("EP", "dv_ttm", "LOW_TURNOVER_20D", "AB_TURN_20_240", "ILLIQ_20D", "IVOL_60D",
            "NEG_MAX_20D", "LOW_VOL_60D", "MOM_240_EX20", "IND_X_MOM240", "log_float_mv")
ALPHAS = (1., 10., 100., 1000., 10000., 100000.)
VALIDATION_YEARS = ("2019", "2020", "2021", "2022")
HORIZON = 20
MIN_TRAIN_MONTHS = 12
STYLE_NAMES = ("market_excess", "size", "ep_value", "low_ivol", "low_turnover")
MODEL_VERSION = "phase25.purged-ridge.v3"


@dataclass(frozen=True)
class HorizonLabels:
    returns: np.ndarray
    exit_constrained: np.ndarray
    reason: np.ndarray
    exit_session: np.ndarray
    available_session: np.ndarray
    entry_blocker: np.ndarray
    constituent_required: bool


def tail_preserving_horizon_returns(tape, entry, horizon=HORIZON, *, end=None, constituent_required=True):
    """Keep every signal-eligible, executable entry and mark or settle blocked exits."""
    end = len(tape.days) if end is None else end
    due = entry + horizon
    if not 0 < entry < end <= len(tape.days) or horizon <= 0:
        raise ValueError("Invalid tail-preserving return bounds")
    n = len(tape.codes)
    result = np.full(n, np.nan)
    constrained = np.zeros(n, dtype=bool)
    reason = np.full(n, "not_entered", dtype=object)
    exits = np.full(n, -1, dtype=int)
    available = exits.copy()
    opens = tape.panel["open"]
    members = getattr(tape, "member", None) if constituent_required else None
    signal_blocker = execution_buy_blockers(constituent_required, membership_row(members, entry-1), n)
    entry_blocker = execution_buy_blockers(constituent_required, membership_row(members, entry), n)
    # Establish signal eligibility first, then test execution-session evidence and prices.
    executable = np.isfinite(opens[entry]) & (opens[entry] > 0)
    entry_allowed = np.equal(entry_blocker, None)
    entry_blocker[entry_allowed & ~tape.buyable[entry]] = "entry_not_buyable"
    entry_blocker[entry_allowed & ~executable] = "invalid_open_price"
    entry_blocker[~tape.opened[entry-1]] = "signal_not_open"
    entry_blocker[np.asarray(tape.star, dtype=bool)] = "unsupported_board"
    signal_rejected = np.not_equal(signal_blocker, None)
    entry_blocker[signal_rejected] = signal_blocker[signal_rejected]
    mask = np.equal(entry_blocker, None)
    rows = HorizonLabels(result, constrained, reason, exits, available, entry_blocker, constituent_required)
    if due >= end:
        reason[mask] = "horizon_not_mature"
        return rows
    terminal = {c: j for j, codes in tape.terminal.items() if entry <= j < end for c in codes}
    for c in np.flatnonzero(mask):
        result[c], exits[c], reason[c] = label_exit(tape, c, entry, due, end, terminal.get(c, end))
        available[c] = max(due, exits[c])
        constrained[c] = reason[c] != "scheduled_open"
    return rows


def label_exit(tape, code, entry, due, end, terminal):
    """Reproduce the ledger's unlock and sale sequence for a fractional entry share."""
    opens = tape.panel["open"]
    shares, cash, proceeds = 1., 0., 0.
    locked = defaultdict(float)
    recorded = {}

    def value(price, quantity):
        if not np.isfinite(price) or price <= 0:
            raise ValueError("An entered tail-preserving label has no admissible valuation")
        return price * quantity

    for session in range(entry, min(end, terminal + 1)):
        if session > entry:
            overnight = shares
            for event in tape.events.get(session, {}).get(code, ()):
                cash += overnight * event["holder_cash"]
                bonus = overnight * event["bonus"]
                if bonus:
                    eligible = tape.session(event["div_listdate"])
                    if eligible < session:
                        raise ValueError("Bonus shares list before the ex session")
                    locked[eligible] += bonus
                    shares += bonus
            for security, notice in tape.transfer_credit.get(session, ()):
                if security == code:
                    base = recorded.pop(notice["notice_id"], 0.)
                    rate = (notice["transferred_shares"] / notice["eligible_shares"]
                            if "eligible_shares" in notice else float(notice["per_ten_shares"]) / 10)
                    credit = base * rate
                    if credit:
                        locked[session + 1] += credit
                        shares += credit
        locked.pop(session, None)

        if session >= due and tape.sellable[session, code]:
            still_locked = sum(locked.values())
            if shares > still_locked:
                proceeds += value(opens[session, code], shares - still_locked)
                shares = still_locked
            if not shares:
                reason = "scheduled_open" if session == due else "delayed_open"
                break
        # The ledger executes opening orders before settling a remaining terminal position.
        if session == terminal:
            evidence = tape.panel["corporate_actions"][tape.codes[code]]["delisting"]
            proceeds += value(tape.marks[tape.session(evidence["last_open"]), code] / 100, shares)
            reason = "delisting_terminal_value"
            break
        if session == end - 1:
            proceeds += value(tape.marks[session, code] / 100, shares)
            reason = "window_end_mark"
            break

        for security, key in tape.transfer_records.get(session, ()):
            if security == code:
                recorded[key] = shares

    return (proceeds + cash) / opens[entry, code] - 1, session, reason


def finite_ranks(values):
    values = np.asarray(values, dtype=float)
    ranks = np.full(len(values), np.nan)
    good = np.isfinite(values)
    ranks[good] = midranks(values[good])
    return ranks


def industry_returns(market, features, industries, end):
    # Aggregate only prior members with observed consecutive endpoints.
    adj = features.adjusted[:end]
    adjacent = ratio(adj[1:], adj[:-1]) - 1
    membership = market.member[:end-1]
    group = np.asarray(industries)
    result = {}
    for industry in sorted(set(group) - {""}):
        ids = np.flatnonzero(group == industry)
        eligible = membership[:,ids] & np.isfinite(adjacent[:,ids])
        count = eligible.sum(axis=1)
        raw = np.divide(np.where(eligible, adjacent[:,ids], 0.).sum(axis=1), count,
                        where=count > 0, out=np.full(end-1, np.nan))
        result[industry] = np.r_[np.nan, np.log1p(raw)]
    return result


def feature_frames(market, industries, end):
    features = Features(market.stock)
    peers = industry_returns(market, features, industries, end)
    sectors = np.asarray(industries)
    tape = market.stock
    rows = {}
    for i in sorted(set(market.weeks) | market.month_end):
        if not 0 < i < end:
            continue
        names = np.flatnonzero(market.member[i] & tape.opened[i])
        x = features.at(i, names)
        previous = tape.panel["circ_mv"][i-1,names]
        log_mv = np.log(previous, where=previous > 0, out=np.full(len(names), np.nan))
        peer_mom = {key: np.expm1(a[i-119:i-19].sum()) for key, a in peers.items()} if i >= 120 else {}
        sector = finite_ranks([peer_mom.get(sectors[c], np.nan) for c in names])
        individual = finite_ranks(x["MOM_240_EX20"])
        prices = features.adjusted[max(0,i-19):i+1,names]
        bias = ratio(prices[-1], prices.mean(axis=0)) - 1 if i >= 19 else np.full(len(names), np.nan)
        fields = dict(x, EP=x["EP_v2"], dv_ttm=tape.panel["dv_ttm"][i-1,names],
                      IND_X_MOM240=(sector + individual) / 2, log_float_mv=log_mv, bias20=bias)
        rows[i] = (names, fields)
    return rows, features


def feature_matrix(fields, keys):
    # All models see the same names. Missing features get the neutral rank.
    signs = {"ILLIQ_20D": -1, "log_float_mv": -1, "de_ratio_90d": -1}
    return np.column_stack([np.nan_to_num((2 * finite_ranks(fields[k]) - 1) * signs.get(k, 1))
                            for k in keys])


def fit_ridge(x, y, alpha):
    center = x.mean(axis=0)
    yc = y - y.mean()
    xc = x - center
    beta = np.linalg.solve(xc.T @ xc / len(y) + alpha * np.eye(x.shape[1]), xc.T @ yc / len(y))
    return float(y.mean() - center @ beta), beta


def available_labels(returns, available, cutoff):
    return np.isfinite(returns) & (available >= 0) & (available < cutoff)


def purged_training(samples, signal, horizon=HORIZON):
    parts = []
    for day, (x, y, available) in samples.items():
        if day + 1 + horizon >= signal:
            continue
        mask = available_labels(y, available, signal)
        if mask.any():
            parts.append((x[mask], y[mask]))
    if len(parts) < MIN_TRAIN_MONTHS:
        return None
    xs, ys = zip(*parts, strict=True)
    return np.concatenate(xs), np.concatenate(ys)


def lock_ridge_alpha(samples, days, is_end):
    forecasts = {a: [] for a in ALPHAS}
    for signal, (x, y, available) in samples.items():
        if signal >= is_end or days[signal][:4] not in VALIDATION_YEARS:
            continue
        train = purged_training(samples, signal)
        target = available_labels(y, available, is_end)
        if train is None or not target.any():
            continue
        for alpha in ALPHAS:
            intercept, beta = fit_ridge(*train, alpha)
            forecasts[alpha].append(float(np.mean((y[target] - intercept - x[target] @ beta) ** 2)))
    scores = {a: float(np.mean(errors)) for a, errors in forecasts.items() if errors}
    if len(scores) != len(ALPHAS):
        raise ValueError("Missing time-split IS Ridge trials")
    return dict(alpha=min(scores, key=scores.__getitem__),
                trials=[dict(alpha=a, validation_months=len(forecasts[a]), mse=scores[a]) for a in scores])


def calibrated_scores(score, train_score, y):
    centered = train_score - train_score.mean()
    variance = np.mean(centered**2)
    covariance = np.mean(centered * (y - y.mean()))
    return score * (max(0., covariance / variance) if variance else 0.)


def score_forecasts(frames, samples, alpha, month_days, *, keys=EXISTING, value_samples=None, weights=None):
    columns = "VALUEDIV_MONTHLY", "FIXED_EXISTING_EQ", "RIDGE_EXISTING"
    scores = {k: {} for k in columns}
    expected = {k: {} for k in columns[1:]}
    if value_samples is not None:
        expected[columns[0]] = {}
    for i in sorted(month_days & frames.keys()):
        names, fields = frames[i]
        value = fields["ValueDiv_v2"]
        scores[columns[0]][i] = dict(zip(names[np.isfinite(value)], value[np.isfinite(value)], strict=True))
        if i < 240:
            continue
        x = feature_matrix(fields, keys)
        train = purged_training(samples, i)
        if train is None:
            continue
        eq = x.mean(axis=1)
        fitted_eq = calibrated_scores(eq, train[0].mean(axis=1), train[1])
        intercept, beta = fit_ridge(*train, alpha)
        if weights is not None:
            weights[i] = beta
        forecast = intercept + x @ beta
        candidates = np.isfinite(value)
        scores[columns[1]][i] = dict(zip(names[candidates], eq[candidates], strict=True))
        scores[columns[2]][i] = dict(zip(names[candidates], forecast[candidates], strict=True))
        expected[columns[1]][i] = dict(zip(names[candidates], fitted_eq[candidates], strict=True))
        expected[columns[2]][i] = scores[columns[2]][i].copy()
        if value_samples is not None:
            value_train = purged_training(value_samples, i)
            if value_train is None:
                raise ValueError("ValueDiv calibration did not share the eligible training months")
            value_rank = feature_matrix(fields, ("ValueDiv_v2",))[:,0]
            fitted_value = calibrated_scores(value_rank, value_train[0][:,0], value_train[1])
            expected[columns[0]][i] = dict(zip(names[candidates], fitted_value[candidates], strict=True))
    common = scores[columns[1]].keys()
    scores[columns[0]] = {i: row for i, row in scores[columns[0]].items() if i in common}
    return scores, expected


def swap_cost(old_price, new_price, old_quantity, budget, day):
    """Estimate the one-tick execution buffer and frozen v2 fees in return units."""
    if min(old_price, new_price, old_quantity, budget) <= 0:
        raise ValueError("A swap needs positive marked notionals")
    new_quantity = affordable(new_price + 1, budget, budget // new_price, day, etf=False, transfer=True)
    if not new_quantity:
        return float("inf")
    old_amount = max(1, old_price - 1) * old_quantity
    new_amount = (new_price + 1) * new_quantity
    total = sum(fees(old_amount, day, sell=True, etf=False, transfer=True))
    total += sum(fees(new_amount, day, sell=False, etf=False, transfer=True))
    return (total + old_quantity + new_quantity) / (new_price * new_quantity)


def allows_swap(new, old, cost):
    return bool(np.isfinite(new) and np.isfinite(old) and new - old > cost)


def arena_replay(market, span, capital, scores, *, slots=3, retain=5, expected=None,
                 eligible=None, industries=None):
    book = StockBook(market, span, capital, 3, detail=True, industries=industries)
    account = book.account
    pending, chosen, plan, decisions = set(), (), {}, []
    for i in range(book.first, book.end):
        prev = i - 1
        book.begin(i)
        if prev in scores:
            signal = scores[prev]
            ranks = sorted(signal, key=lambda c: (-signal[c], int(c)))
            held = book.positions
            budget = (book.nav[-1] if book.nav else account.initial) // slots
            prices = market.close_ticks[STOCK][prev]
            priority = (c for c in ranks[:retain] if c in held)
            choices = [c for c in dict.fromkeys((*priority, *ranks)) if 105 * int(prices[c]) <= budget][:slots]
            forecast = expected.get(prev, {}) if expected is not None else None
            gates = []
            if forecast is not None:
                retained = [c for c in held if c in signal and c not in choices and
                            (eligible is None or c in eligible.get(prev, ()))]
                retained.sort(key=lambda c: (-forecast.get(c, -np.inf), int(c)))
                entries = [c for c in choices if c not in held]
                for old, new in zip(retained, entries):
                    cost = swap_cost(int(prices[old]), int(prices[new]), held[old].shares, budget, market.days[i])
                    new_estimate, old_estimate = forecast.get(new, np.nan), forecast.get(old, np.nan)
                    swap = allows_swap(new_estimate, old_estimate, cost)
                    if not swap:
                        choices[choices.index(new)] = old
                    gates.append(dict(old=market.stock.codes[old], new=market.stock.codes[new], swap=swap,
                                      advantage=float(new_estimate-old_estimate) if np.isfinite(new_estimate-old_estimate) else None,
                                      cost=cost if np.isfinite(cost) else None))
            chosen = tuple(choices)
            plan = {}
            for c in chosen:
                mark = int(prices[c])
                price = execution_price(mark, None, sell=False, mode=SLIP_TICK)
                plan[c] = budget, affordable(price, budget, budget//price, market.days[prev], etf=False, transfer=True)
            pending = set(chosen) | held.keys()
            account.stats["rebalance_events"] += 1
            decisions.append(dict(day=market.days[prev], forecast_count=len(signal),
                                  target=[market.stock.codes[c] for c in chosen],
                                  order_intents=[market.stock.codes[c] for c in sorted(pending)], swaps=gates))
        if pending:
            targets(account, market, i, (pending, set()), (chosen, ()),
                    (book.equity(i, close=False), 0), (slots, 1), plan)
        book.finish(i, pending)
    result = book.result()
    result.update(decisions=decisions, etf_forecasts={})
    return result


def prediction_records(market, forecasts, config_hash, model_version=MODEL_VERSION):
    captured = datetime.now(timezone.utc).isoformat()
    previous = "0" * 64
    for i, rows in sorted(forecasts.items()):
        if i+1 >= len(market.days):
            continue
        for c, prediction in sorted(rows.items()):
            day, code = market.days[i], market.stock.codes[c]
            key = f"{model_version}|{config_hash}|{day}|{code}"
            record = dict(model_version=model_version, config_hash=config_hash, data_cutoff_date=day,
                          captured_at_utc=captured, first_executable_date=market.days[i+1],
                          signal_id=hashlib.sha256(key.encode()).hexdigest(), ts_code=code,
                          prediction=float(prediction), historical_replay=True, previous_sha256=previous)
            previous = hashlib.sha256(json.dumps(record, sort_keys=True, allow_nan=False).encode()).hexdigest()
            record["record_sha256"] = previous
            yield record


def style_returns(market, features, end):
    result = np.full((end, len(STYLE_NAMES)), np.nan)
    for i in range(241, end):
        names = np.flatnonzero(market.member[i-1] & market.stock.opened[i-1])
        target = features.returns[i,names]
        x = features.at(i-1, names)
        mv = market.stock.panel["circ_mv"][i-2,names]
        if np.isfinite(target).any():
            result[i,0] = np.nanmean(target)
        for j, factor in enumerate((-mv, x["EP_v2"], x["IVOL_60D"], x["LOW_TURNOVER_20D"]), 1):
            # Sort without asking whether the subsequent return is present.
            valid = np.flatnonzero(np.isfinite(factor))
            order = valid[np.argsort(factor[valid], kind="stable")]
            tails = len(order) // 5
            if tails and np.any(np.isfinite(target[order[-tails:]])) and np.any(np.isfinite(target[order[:tails]])):
                result[i,j] = np.nanmean(target[order[-tails:]]) - np.nanmean(target[order[:tails]])
    return result


def in_project_style_attribution(y, factors, lag=20):
    valid = np.isfinite(y) & np.isfinite(factors).all(axis=1)
    y = y[valid]
    design = np.column_stack((np.ones(len(y)), factors[valid]))
    if len(y) < 2 * (lag + len(STYLE_NAMES)) or np.linalg.matrix_rank(design) != design.shape[1]:
        return dict(sessions=len(y), status="insufficient")
    bread = np.linalg.inv(design.T @ design)
    beta = bread @ design.T @ y
    z = design * (y - design @ beta)[:,None]
    covariance = z.T @ z
    for k in range(1, lag+1):
        cross = z[k:].T @ z[:-k]
        covariance += (1 - k/(lag+1)) * (cross + cross.T)
    variance = (bread @ covariance @ bread)[0,0]
    return dict(status="evaluated", sessions=len(y), hac_lag=lag, alpha_annualized=float(beta[0] * 242),
                alpha_hac_t=float(beta[0] / np.sqrt(variance)) if variance > 0 else None,
                loadings={key: float(value) for key, value in zip(STYLE_NAMES, beta[1:], strict=True)})
