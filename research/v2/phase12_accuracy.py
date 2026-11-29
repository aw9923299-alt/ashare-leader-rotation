"""Point-in-time forecasts, maturity scoring, and the isolated forecast journal."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import date
import json
import sqlite3
from statistics import fmean

import numpy as np

from core.factor_court import midranks
from core.integrity import IntegrityError
from research.pit import forward_session as fs
from research.v2 import phase12_indcap as indcap
from research.v2.factors import OpenSessionMomentum, value_scores_v2
from research.v2.phase12_observer import CROSS_CODES, SETTINGS, x3_schedule, xasset_snapshot, xasset_tape
from research.v2.study import CAPITALS, Study, phase6
from research.v2.inputs import Market
from scripts.run_phase9b_xasset_tr import ROTATION, rank_slots

DB_NAME = "forecast_audit.sqlite3"
HISTORY = "phase12_accuracy_history.json"
START = "2016-01-04"
MAIN = CAPITALS[0]
HORIZONS = (1, 5, 20)
SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts (
    id TEXT PRIMARY KEY, capital INTEGER NOT NULL, day TEXT NOT NULL, prediction TEXT NOT NULL, result TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS forecast_cap_day ON forecasts(capital, day);
CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY CHECK(id=1), as_of TEXT NOT NULL);
"""


def number(value):
    return float(value) if np.isfinite(value) else None


def last_observation(prices, available):
    indices = np.maximum.accumulate(np.where(available, np.arange(len(prices))[:, None], -1), axis=0)
    return np.where(indices >= 0, np.take_along_axis(prices, np.maximum(0, indices), axis=0), np.nan)


class Evidence:
    def __init__(self, days, codes, stock_adj, stock_open, member, funds, etf_adj, etf_open, index, delisted):
        self.days = days
        self.stock = last_observation(stock_adj, stock_open & np.isfinite(stock_adj) & (stock_adj > 0))
        self.fund = last_observation(etf_adj, etf_open & np.isfinite(etf_adj) & (etf_adj > 0))
        self.codes = {code: col for col, code in enumerate(codes)}
        self.funds = {code: col for col, code in enumerate(funds)}
        self.index = index
        self.stock_observed = None
        self.sidecar_last = None
        self.etf5 = len(funds) - sum(code in CROSS_CODES for code in funds)
        self.month_ends = [i for i in range(len(days)-1) if days[i][:7] != days[i+1][:7]]
        # Terminal settlements are omitted from price scoring after their signed date.
        for code, day in delisted.items():
            if code in self.codes:
                self.stock[bisect_left(days, day):, self.codes[code]] = np.nan
        with np.errstate(divide="ignore", invalid="ignore"):
            daily = self.stock[1:] / self.stock[:-1] - 1
        valid = member[:-1] & np.isfinite(daily)
        # Daily equal weight uses membership known at the preceding close.
        step = np.divide(np.where(valid, daily, 0.).sum(axis=1), valid.sum(axis=1),
                         out=np.zeros(len(days)-1), where=valid.any(axis=1))
        self.ew = np.r_[1., np.cumprod(1 + step)]

    def returns(self, asset, i, j, code):
        if j >= len(self.days):
            return None
        if asset == "stock" and code in self.codes:
            col = self.codes[code]
            if self.stock_observed is not None and not self.stock_observed[j, col]:
                return None
            values = self.stock[:, col]
        elif asset == "etf" and code in self.funds:
            if code in CROSS_CODES and self.sidecar_last is not None and j > self.sidecar_last:
                return None
            values = self.fund[:, self.funds[code]]
        else:
            return None
        if values[i] > 0:
            return number(100 * (values[j] / values[i] - 1))
        return None

    def benchmark(self, i, j):
        return 100 * (self.ew[j] / self.ew[i] - 1)


def prediction(day, kind, *, code=None, old_code=None, action=None, scores=None, weak=None):
    return dict(day=day, kind=kind, code=code, old_code=old_code, action=action,
                scores=scores, weak=weak)


def score_prediction(tape, event, through):
    i = bisect_left(tape.days, event["day"])
    stop = bisect_right(tape.days, through) - 1
    kind, code = event["kind"], event["code"]
    row = {key: event[key] for key in ("day", "kind", "code", "old_code", "action", "weak")}
    row.update(status="pending_maturity", due_day=None)
    for h in HORIZONS:
        row.update({f"return_{h}d_pct": None, f"excess_{h}d_pp": None})
    if i >= len(tape.days) or tape.days[i] != event["day"] or i > stop:
        return row
    if kind in ("etf5", "x3"):
        j = next((k for k in tape.month_ends if k > i), len(tape.days))
        end = j
        for h in HORIZONS:
            if i+h <= stop:
                outcome = tape.returns("etf", i, i+h, code)
                row[f"return_{h}d_pct"] = outcome
                with np.errstate(divide="ignore", invalid="ignore"):
                    peers = tape.fund[i+h, :tape.etf5] / tape.fund[i, :tape.etf5] - 1
                if outcome is not None and len(peers) and np.isfinite(peers).all():
                    row[f"excess_{h}d_pp"] = outcome - float(100 * peers.mean())
        if j <= stop:
            result = tape.returns("etf", i, j, code)
            with np.errstate(divide="ignore", invalid="ignore"):
                peers = tape.fund[j, :tape.etf5] / tape.fund[i, :tape.etf5] - 1
            index = 100 * (tape.index[j] / tape.index[i] - 1)
            bench = float(100 * peers.mean()) if len(peers) and np.isfinite(peers).all() else None
            row.update(month_return_pct=result, month_excess_pp=result - bench if result is not None and bench is not None else None,
                       month_index_excess_pp=result - index if result is not None else None)
    else:
        end = i + 20
        for h in HORIZONS:
            j = i + h
            if j > stop or kind == "rank":
                continue
            if kind == "m200":
                row[f"return_{h}d_pct"] = 100 * (tape.index[j] / tape.index[i] - 1)
                continue
            result = tape.returns("stock", i, j, code)
            row[f"return_{h}d_pct"] = result
            if result is not None:
                row[f"excess_{h}d_pp"] = result - tape.benchmark(i, j)
        if end <= stop and kind == "rank":
            pairs = [(score, tape.returns("stock", i, end, symbol)) for symbol, score in event["scores"].items()]
            usable = [(x, y) for x, y in pairs if y is not None]
            row["rank_sample_count"] = len(usable)
            if len(usable) >= 3:
                x, y = map(lambda v: midranks(np.asarray(v)), zip(*usable))
                row["rank_ic"] = number(np.corrcoef(x, y)[0, 1]) if np.ptp(x) and np.ptp(y) else None
        if end <= stop and kind == "swap":
            current = row["return_20d_pct"]
            former = tape.returns("stock", i, end, event["old_code"])
            row["swap_alpha_20d_pp"] = current - former if current is not None and former is not None else None
    if end < len(tape.days):
        row["due_day"] = tape.days[end]
    if end <= stop:
        score_field = {"stock": "excess_20d_pp", "rank": "rank_ic", "swap": "swap_alpha_20d_pp",
                       "m200": "return_20d_pct", "etf5": "month_excess_pp", "x3": "month_excess_pp"}[kind]
        row["status"] = "matured" if row.get(score_field) is not None else "data_unavailable"
    return row


def swap_predictions(day, previous, current):
    return [prediction(day, "swap", code=new, old_code=old, action="swap")
            for old, new in zip(sorted(set(previous) - set(current)), sorted(set(current) - set(previous)))]


def summarize(rows):
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda row: row["day"]):
        groups[row["kind"]].append(row)

    def values(kind, key):
        return [r[key] for r in groups[kind] if r.get(key) is not None]

    def avg(series):
        return fmean(series) if series else None

    def hit(series, *, negative=False):
        return 100 * fmean(v < 0 if negative else v > 0 for v in series) if series else None

    ic, points = [], []
    for row in groups["rank"]:
        if row.get("rank_ic") is not None:
            ic.append(row["rank_ic"])
            points.append(dict(day=row["day"], maturity_day=row["due_day"], rank_ic=ic[-1],
                               rolling_ic_12w=fmean(ic[-12:]) if len(ic) >= 12 else None))
    rolling = points[-1]["rolling_ic_12w"] if points else None
    weak = [r["return_20d_pct"] for r in groups["m200"] if r["weak"] and r["return_20d_pct"] is not None]
    strong = [r["return_20d_pct"] for r in groups["m200"] if not r["weak"] and r["return_20d_pct"] is not None]
    swap, ex5, ex20 = values("swap", "swap_alpha_20d_pp"), values("stock", "excess_5d_pp"), values("stock", "excess_20d_pp")
    etf = values("etf5", "month_excess_pp")
    etf_index = values("etf5", "month_index_excess_pp")
    return dict(stock_hit_rate_5d_pct=hit(ex5), stock_hit_rate_20d_pct=hit(ex20),
                avg_excess_20d_pp=avg(ex20), rolling_ic_12w=rolling,
                factor_decay_warning=rolling is not None and rolling < 0,
                swap_win_rate_pct=hit(swap), swap_avg_alpha_20d_pp=avg(swap),
                swap_sum_alpha_20d_pp=sum(swap) if swap else None, etf_top1_hit_rate_pct=hit(etf),
                etf_top1_avg_excess_pp=avg(etf), etf_top1_index_hit_rate_pct=hit(etf_index),
                etf_top1_index_excess_pp=avg(etf_index),
                x3_etf_hit_rate_pct=hit(values("x3", "month_excess_pp")),
                x3_etf_avg_excess_pp=avg(values("x3", "month_excess_pp")), m200_timing_hit_rate_pct=hit(weak, negative=True),
                m200_avoided_decline_count=sum(x < 0 for x in weak), m200_missed_up_count=sum(x > 0 for x in weak),
                m200_weak_avg_20d_pct=avg(weak), m200_strong_avg_20d_pct=avg(strong),
                rolling_ic_series=points, recent_signals=sorted([r for r in rows if r["kind"] not in ("rank", "swap")],
                                                                key=lambda r: r["day"], reverse=True)[:30],
                recent_swaps=sorted(groups["swap"], key=lambda r: r["day"], reverse=True)[:30],
                counts=dict(stock_5d=len(ex5), stock_20d=len(ex20), rank_ic=len(ic), swaps=len(swap), etf=len(etf),
                            weak_weeks=len(weak), signals=len(rows)))


def ranks(codes, panel, opened, member, i):
    ids = np.flatnonzero(opened[i] & member[i])
    scores = value_scores_v2(panel["pe_ttm"][i-1, ids], panel["dv_ttm"][i-1, ids])[2]
    return {codes[c]: float(score) for c, score in zip(ids, scores, strict=True) if np.isfinite(score)}


def stock_predictions(day, previous, chosen):
    return [prediction(day, "stock", code=code, action="hold" if code in previous else "buy") for code in chosen]


def historical(root):
    phase6.runtime()
    base = Market(root)
    study = Study(base, root)
    study.prepare(len(base.days))
    panel, actions = xasset_snapshot()
    cross = xasset_tape(base, panel, actions)
    stock = base.stock
    delisted = {code: date.fromisoformat(pack["delisting"]["delist_date"]).isoformat()
                for code, pack in stock.panel["corporate_actions"].items() if pack["delisting"]}
    evidence = Evidence(base.days, stock.codes, stock.panel["close"] * stock.panel["adj_factor"], stock.opened,
                        base.member, cross.etf.codes, cross.etf.adjusted, cross.etf.opened, stock.index_close, delisted)
    industries = indcap.industries_for(root, stock.codes)
    x3 = x3_schedule(cross, base.month_end)
    by_capital, records = {}, {}
    for capital in CAPITALS:
        book = indcap.replay(base, (START, base.days[-1]), capital, SETTINGS, study.defense[True],
                             study.attack[True], industries, trace=True)
        events, previous = [], ()
        columns = {code: j for j, code in enumerate(stock.codes)}
        for offset, holdings in enumerate(book["positions"]):
            i = book["first"] + offset
            day = base.days[i]
            current = tuple(r["code"] for r in holdings if r["asset"] == "stock")
            events.extend(swap_predictions(day, previous, current))
            previous = current
            if i in study.defense[True]:
                # Signal-close sizing proxy uses the known stock sleeve value and retained names.
                budget = book["stock_sleeve_close_cents"][offset] // 3
                picked = indcap.select_defense(study.defense[True][i], {columns[c] for c in current},
                                              industries, None, stock.marks[i], budget)
                events.extend(stock_predictions(day, current, [stock.codes[c] for c in picked]))
                events.append(prediction(day, "rank", scores=ranks(stock.codes, stock.panel, stock.opened, base.member, i)))
                events.append(prediction(day, "m200", weak=bool(base.weak[i])))
            if study.attack[True].get(i):
                events.append(prediction(day, "etf5", code=base.etf.codes[study.attack[True][i][0]], action="select"))
            if i in x3:
                events.extend(prediction(day, "x3", code=cross.etf.codes[c], action="select") for c in x3[i])
        rows = [score_prediction(evidence, event, base.days[-1]) for event in events]
        records[str(capital)] = rows
        by_capital[str(capital)] = summarize(rows)
    return dict(as_of=base.days[-1], first=START, market_http_requests=0, capitals=by_capital,
                results_by_capital=records, **base.coverage)


def db_path(settings):
    path = settings.shadow_dir / "audit" / DB_NAME
    if (path.parent.resolve() != path.parent or path.is_symlink()
            or any(p.exists() and (p.is_symlink() or p.stat().st_nlink != 1 or p.samefile(settings.database))
                   for p in (path, *(path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))))):
        raise IntegrityError("Forecast journal must be physically separate from the shadow ledger")
    return path


def live_refresh(settings):
    from backend.app.db import read_snapshot
    from backend.app.services.market_service import market_view
    from scripts.collect_xasset_sidecar import read_quotes
    from research.v2.phase12_observer import source_entries

    entries = source_entries(settings.database)
    if not entries:
        return {"signals": 0, "market_http_requests": 0}
    last = entries[-1][0]
    view = market_view(settings)
    last = min(last, view.as_of)
    entries = [(day, parts) for day, parts in entries if day <= last]
    # Archive the existing eight-fund X3 definition and use the stock ledger's date axis.
    width = len(view.dates)
    etf_close = (view.etf["close"][:width] * view.etf["adj_factor"][:width]).copy()
    etf_open = view.fund_opened[:width].copy()
    for code in CROSS_CODES:
        etf_open[len(view.dates) - len(entries):, view.fund_cols[code]] = False
        etf_close[len(view.dates) - len(entries):, view.fund_cols[code]] = np.nan
    quote_folder = settings.shadow_dir / "observer_v12/xasset_quotes"
    quote_packets = read_quotes(quote_folder, entries)
    for day, packet in quote_packets.items():
        i = bisect_left(view.dates, day)
        for code, quote in packet["quotes"].items():
            c = view.fund_cols[code]
            etf_open[i, c] = quote["status"] == "open"
            etf_close[i, c] = quote["close"] * quote["adj_factor"]
    evidence = Evidence(view.dates, view.codes, view.stock["close"] * view.stock["adj_factor"], view.opened,
                        view.member, view.funds, etf_close, etf_open, view.index, view.delisted)
    evidence.etf5 = len(view.funds) - len(view.xmanifest["verified_sidecar_codes"])
    evidence.sidecar_last = bisect_left(view.dates, next(reversed(quote_packets), fs.FREEZE))
    evidence.stock_observed = np.ones_like(view.opened, dtype=bool)
    for day, parts in entries:
        i = bisect_left(view.dates, day)
        evidence.stock_observed[i] = False
        evidence.stock_observed[i, [view.cols[code] for code in parts["stocks_opening"]["rows"]]] = True
    calendar_month_ends = {day for _, p in entries for day, following in zip(
        p["calendar"]["sessions"], p["calendar"]["sessions"][1:]) if day[:7] != following[:7]}
    evidence.month_ends = sorted({*evidence.month_ends, *(i for i, day in enumerate(evidence.days) if day in calendar_month_ends)})
    with read_snapshot(settings.database) as source:
        signals = list(source.execute("SELECT day,signals FROM sessions WHERE day>=? AND day<=? ORDER BY day", (fs.FREEZE, last)))
        holdings = defaultdict(list)
        for r in source.execute("""SELECT day,capital,code FROM holdings WHERE account='E4M' AND asset='stock'
                                 AND day>=? AND day<=? ORDER BY code""", (fs.FREEZE, last)):
            holdings[r["day"], r["capital"]].append(r["code"])
    momentum = OpenSessionMomentum(etf_close, etf_open)
    x3_cols = tuple(i for i, code in enumerate(view.funds) if code in CROSS_CODES or i < evidence.etf5)
    bond = view.fund_cols["511010.SH"]
    records = []
    for capital in CAPITALS:
        previous = ()
        for day, raw in signals:
            flags = json.loads(raw)
            i = bisect_left(view.dates, day)
            current = holdings[day, capital]
            events = swap_predictions(day, previous, current)
            previous = current
            if flags.get("defense_due"):
                scores = ranks(view.codes, view.stock, view.opened, view.member, i)
                ordered = flags.get("defense", [])
                preferred = [c for c in ordered[:5] if c in current]
                chosen = [c for c in dict.fromkeys([*preferred, *ordered])
                          if np.isfinite(view.stock["close"][i, view.cols[c]])
                          and 105 * view.stock["close"][i, view.cols[c]] <= capital / 6][:3]
                events.extend(stock_predictions(day, current, chosen))
                events.append(prediction(day, "rank", scores=scores))
            if flags["m200"]["weekly_as_of"] == day:
                events.append(prediction(day, "m200", weak=flags["m200"]["state"] == "weak"))
            if flags.get("attack"):
                events.append(prediction(day, "etf5", code=flags["attack"][0], action="select"))
            if flags.get("attack_due") and all(etf_open[i, view.fund_cols[c]] for c in CROSS_CODES):
                slots = rank_slots(momentum, i, x3_cols, ROTATION[2], bond)
                events.extend(prediction(day, "x3", code=view.funds[c], action="select") for c in dict.fromkeys(slots))
            for event in events:
                result = score_prediction(evidence, event, last)
                key = "/".join((str(capital), day, event["kind"], event["old_code"] or "", event["code"] or ""))
                records.append((key, capital, day, encode(event), encode(result)))
    path = db_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            prior = {r[0]: r[1:] for r in db.execute("SELECT id,prediction,result FROM forecasts")}
            for record in records:
                old = prior.get(record[0])
                if old and old[0] != record[3]:
                    raise IntegrityError(f"Previously captured prediction changed: {record[0]}")
                if old is None:
                    db.execute("INSERT INTO forecasts VALUES (?,?,?,?,?)", record)
                elif old[1] != record[4]:
                    db.execute("UPDATE forecasts SET result=? WHERE id=?", (record[4], record[0]))
            db.execute("INSERT INTO metadata VALUES (1,?) ON CONFLICT(id) DO UPDATE SET as_of=excluded.as_of "
                       "WHERE excluded.as_of>metadata.as_of", (last,))
    return dict(signals=len(records), as_of=last, market_http_requests=0)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
