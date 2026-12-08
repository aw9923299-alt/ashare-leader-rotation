"""PR #28 v1.1 point-in-time rankings, ERP regime and confirmed structural exits."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from itertools import groupby
import json
from math import isclose, isfinite
import os

import numpy as np

from core.research_ledger import market_hysteresis
from research.v2.frictions import SLIP_TICK, clip_order, execution_price
from research.v2.phase25a_zero_http_audit import wilder_atr


VERSION = "1.1"
RESEARCH_ID = "alr.pr28.roe-erp-fractal"
IS = ("2016-01-04", "2023-01-20")
OOS = ("2023-01-21", "2026-11-20")
CAPITAL = 450_000
SEED = 28001
PE_SOURCE = "CSI300.FULL.PE_TTM"
YIELD_SOURCE = "CHINABOND.CGB.10Y"
PRICE_REL_TOL = 1e-12
CN = timezone(timedelta(hours=8))
QUARTERS = ("03-31", "06-30", "09-30", "12-31")
STRONG, WEAK, UNLOCKED = "strong", "weak", "unlocked_neutral"


def finite(x):
    return x is not None and isfinite(x)


def strict_below(a, b):
    return a < b and not isclose(a, b, rel_tol=PRICE_REL_TOL, abs_tol=0.)


def canonical(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


def open_ranks(values):
    """Rank on this metric's finite set, including unknown-industry observations."""
    result = dict.fromkeys(values)
    ordered = sorted((value, key) for key, value in values.items() if finite(value))
    count, low = len(ordered), 0
    for _, block in groupby(ordered, key=lambda pair: pair[0]):
        ties = list(block)
        rank = (low + .5 * len(ties)) / count
        result.update((key, rank) for _, key in ties)
        low += len(ties)
    return result


def shrunk_ranks(values, industries):
    world = open_ranks(values)
    groups = defaultdict(dict)
    for key, value in values.items():
        if world[key] is not None and (sector := industries.get(key)):
            groups[sector][key] = value
    result = dict.fromkeys(values)
    for group in groups.values():
        n = len(group)
        for key, rank in open_ranks(group).items():
            result[key] = (n * rank + 5 * world[key]) / (n + 5)
    return result


def quality_ranks(ttm, change, industries):
    level, slope = shrunk_ranks(ttm, industries), shrunk_ranks(change, industries)
    combined = {key: (level[key] + slope[key]) / 2
                if level.get(key) is not None and slope.get(key) is not None else None
                for key in sorted(level.keys() | slope.keys())}
    return level, slope, combined


@dataclass(frozen=True)
class Statement:
    code: str
    kind: str
    period: str
    value: float | None
    f_ann_date: str | None
    ann_date: str | None = None
    report_type: str = "1"
    update_flag: str = "0"
    available_date: str | None = None
    evidence: str | None = None


@dataclass(frozen=True)
class Industry:
    code: str
    industry: str
    effective_from: str
    visible_date: str
    effective_until: str | None = None
    evidence: str | None = None
    out_visible_date: str | None = None


def industry_at(rows, day):
    active = [r for r in rows if r.visible_date <= day and r.effective_from <= day
              and (r.effective_until is None or day < r.effective_until) and r.industry]
    if not active:
        return None
    effective = max(r.effective_from for r in active)
    latest = {r.industry for r in active if r.effective_from == effective}
    return next(iter(latest)) if len(latest) == 1 else None


def first_releases(rows, day):
    """Build two separate as-of tables. Reject conflicts at the first disclosed date."""
    candidates = defaultdict(list)
    for row in rows:
        if row.report_type != "1" or row.update_flag != "0" or row.kind not in ("income", "equity"):
            continue
        released = row.f_ann_date or row.ann_date
        if (released is None or (not row.f_ann_date and not row.evidence)
                or day <= max(released, row.available_date or released)
                or released < row.period or row.period[5:] not in QUARTERS):
            continue
        candidates[row.kind, row.period].append((released, "f_ann_date" if row.f_ann_date else "ann_date", row.value))
    values, sources, reasons = {}, {}, {}
    for key, options in sorted(candidates.items()):
        earliest = min(r[0] for r in options)
        first = [r for r in options if r[0] == earliest]
        distinct = {r[2] if finite(r[2]) else None for r in first}
        values[key] = next(iter(distinct)) if len(distinct) == 1 else None
        sources[key] = "f_ann_date" if any(r[1] == "f_ann_date" for r in first) else "ann_date"
        if values[key] is None:
            reasons[key] = "first_release_conflict" if len(distinct) > 1 else "nonfinite_statement"
    return values, sources, reasons


@dataclass(frozen=True)
class ROE:
    anchor: str | None
    ttm: float | None
    change: float | None
    anchor_sources: dict
    reasons: tuple


def roe_snapshot(rows, day):
    values, sources, bad = first_releases(rows, day)
    if not values:
        return ROE(None, None, None, {}, ("no_visible_first_release",))
    anchor = max(period for _, period in values)
    anchor_sources = {kind: sources.get((kind, anchor)) for kind in ("income", "equity")}
    if (date.fromisoformat(day) - date.fromisoformat(anchor)).days > 210:
        return ROE(anchor, None, None, anchor_sources, ("anchor_stale",))
    y, quarter = int(anchor[:4]), QUARTERS.index(anchor[5:])

    def period(year, q):
        return f"{year}-{QUARTERS[q]}"

    reasons = set()

    def figure(kind, year, q):
        key = (kind, period(year, q))
        value = values.get(key)
        if value is None:
            reasons.add((kind, key[1], bad.get(key, "missing_first_release")))
        return value

    def divide(profit, start, end):
        if any(v is not None and v <= 0 for v in (start, end)):
            reasons.add(("equity", "", "nonpositive_equity"))
        if profit is not None and start is not None and end is not None and min(start, end) > 0:
            return profit / (start / 2 + end / 2)
        return None

    cumulative = figure("income", y, quarter)
    equity = figure("equity", y, quarter)
    if quarter != 3:
        prior_fy, prior_ytd = figure("income", y-1, 3), figure("income", y-1, quarter)
        ttm_profit = cumulative + prior_fy - prior_ytd if None not in (cumulative, prior_fy, prior_ytd) else None
    else:
        ttm_profit = cumulative
    ttm = divide(ttm_profit, figure("equity", y-1, quarter), equity)

    def quarterly(year):
        end = figure("equity", year, quarter)
        prev_year, prev_q = (year, quarter - 1) if quarter else (year - 1, 3)
        start = figure("equity", prev_year, prev_q)
        profit = figure("income", year, quarter)
        if quarter:
            prior = figure("income", year, quarter - 1)
            profit = profit - prior if None not in (profit, prior) else None
        return divide(profit, start, end)

    now, prior = quarterly(y), quarterly(y-1)
    return ROE(anchor, ttm, now - prior if None not in (now, prior) else None, anchor_sources,
               tuple(sorted(reasons)))


def quality_frame(day, codes, statements, industry):
    books = {c: roe_snapshot(statements.get(c, ()), day) for c in sorted(codes)}
    sectors = {c: industry_at(industry.get(c, ()), day) for c in books}
    ttm = {c: r.ttm for c, r in books.items()}
    change = {c: r.change for c, r in books.items()}
    ranked = quality_ranks(ttm, change, sectors)
    coverage = {}
    for code, sector in sectors.items():
        counts = coverage.setdefault(sector or "(unknown)", Counter())
        counts.update(names=1, ttm=int(finite(ttm[code])), change=int(finite(change[code])),
                      composite=int(ranked[2][code] is not None))
    missing = Counter((r if isinstance(r, str) else r[-1]) for book in books.values() for r in book.reasons)
    if unknown := sum(x is None for x in sectors.values()):
        missing["industry_unknown"] = unknown
    return dict(day=day, rows=books, sectors=sectors, ttm=ranked[0], change=ranked[1], composite=ranked[2],
                coverage=coverage, missing=missing)


@dataclass(frozen=True)
class Valuation:
    day: str
    value: float
    unit: str
    source: str
    published_at: str
    available_at: str
    evidence: str


def visible_valuation(day, rows, source, unit, cutoff):
    eligible = []
    issues = set()
    for row in rows:
        if row.day != day:
            continue
        if row.source != source:
            issues.add("wrong_source")
            continue
        if row.unit != unit:
            issues.add("wrong_unit")
            continue
        try:
            published = datetime.fromisoformat(row.published_at)
            available = datetime.fromisoformat(row.available_at)
            valid_clock = (published.utcoffset() is not None and available.utcoffset() is not None
                           and row.day == published.astimezone(CN).date().isoformat() and available >= published)
        except (ValueError, TypeError):
            valid_clock = False
        if not valid_clock or not row.evidence:
            issues.add("unverified_clock_or_version")
        elif available > cutoff:
            issues.add("after_cutoff")
        elif not finite(row.value) or (source == PE_SOURCE and row.value <= 0):
            issues.add("invalid_value")
        else:
            eligible.append((published, row.value))
    if not eligible:
        return None, tuple(sorted(issues or {"source_missing"}))
    first = min(r[0] for r in eligible)
    values = {v for published, v in eligible if published == first}
    if len(values) != 1:
        return None, ("conflicting_first_version",)
    return values.pop(), ()


def erp_at(day, pe, yields, *, hour=18):
    cutoff = datetime.combine(date.fromisoformat(day), time(hour), CN)
    value, price_issues = visible_valuation(day, pe, PE_SOURCE, "multiple", cutoff)
    rate, bond_issues = visible_valuation(day, yields, YIELD_SOURCE, "percent", cutoff)
    return (1 / value - rate / 100 if None not in (value, rate) else None,
            {PE_SOURCE: price_issues, YIELD_SOURCE: bond_issues})


def erp_ecdf(history, *, window=1260, minimum=252):
    if not history or not finite(history[-1]):
        return None
    valid = [x for x in history[-window:] if finite(x)]
    if len(valid) < minimum:
        return None
    return sum(x <= history[-1] for x in valid), len(valid)


def macro_transition(previous, m200, rank, close, ma20, close_5):
    if m200 == STRONG:
        return STRONG, "strong_override"
    if m200 is None:
        return previous, "m200_unavailable"
    if m200 != WEAK:
        raise ValueError("Unknown M200 state")
    price_ready = finite(close) and finite(ma20)
    if previous == UNLOCKED:
        if not price_ready:
            return previous, "exit_price_unavailable"
        below = Decimal(str(close)) * 100 < Decimal(str(ma20)) * 98
        return (WEAK, "price_exit") if below else (UNLOCKED, "held")
    if (rank is not None and 5 * rank[0] >= 4 * rank[1] and price_ready and finite(close_5)
            and close > ma20 and close > close_5):
        return UNLOCKED, "erp_and_right_side"
    return WEAK, "no_new_unlock"


def attack_budget(state, budget):
    if budget < 0 or state not in (STRONG, WEAK, UNLOCKED):
        raise ValueError("Attack budget requires a ready state and a nonnegative budget")
    equity = budget if state == STRONG else budget // 2 if state == UNLOCKED else 0
    return equity, budget - equity


class MacroLog:
    def __init__(self):
        self.rows, self.closes, self.erp = [], [], []
        self.regime, self.state = None, None

    def step(self, day, close, erp):
        if self.rows and day <= self.rows[-1]["day"]:
            raise ValueError("ERP updates must follow unique exchange sessions")
        close = float(close) if finite(close) and close > 0 else None
        erp = float(erp) if finite(erp) else None
        self.closes.append(close)
        self.erp.append(erp)

        def average(n):
            tail = self.closes[-n:]
            return sum(tail) / n if len(tail) == n and None not in tail else None

        ma200, ma20 = average(200), average(20)
        state_before = self.state
        rank = erp_ecdf(self.erp)
        ready = ma200 is not None
        if ready:
            self.regime = market_hysteresis(close, ma200, self.regime)
        m200 = (WEAK if self.regime else STRONG) if ready else None
        self.state, reason = macro_transition(self.state, m200, rank, close, ma20,
                                              self.closes[-6] if len(self.closes) >= 6 else None)
        row = dict(day=day, decision_at=day + "T18:00:00+08:00", close=close, erp=erp, ecdf=list(rank) if rank is not None else None, ma20=ma20,
                   ma200=ma200, m200=m200, before=state_before, state=self.state, executable=ready,
                   reason="warmup" if len(self.rows) < 199 else reason)
        self.rows.append(row)
        return row

    @classmethod
    def restore(cls, rows):
        state = cls()
        for row in rows:
            if row != state.step(row["day"], row["close"], row["erp"]):
                raise ValueError("Invalid ERP state log")
        return state


@dataclass(frozen=True)
class Candle:
    high: float
    low: float
    high_at: str
    low_at: str
    start: str
    end: str


@dataclass(frozen=True)
class Pivot:
    kind: str
    center_k: int
    price: float
    extreme_date: str
    confirmed_at: str

    @property
    def event_id(self):
        return f"{self.kind}:{self.center_k}:{self.confirmed_at}"


class Geometry:
    def __init__(self):
        self.bars, self.events = [], []

    def step(self, day, high, low):
        if not finite(high) or not finite(low) or high < low or self.bars and day <= self.bars[-1].end:
            raise ValueError("Invalid or unordered adjusted candle")
        bars = self.bars
        if bars:
            last = bars[-1]
            high_rises, high_falls = strict_below(last.high, high), strict_below(high, last.high)
            low_rises, low_falls = strict_below(last.low, low), strict_below(low, last.low)
            if (not high_rises and not low_falls) or (not high_falls and not low_rises):
                up = len(bars) == 1 or strict_below(bars[-2].high, last.high)
                new_high = high_rises if up else high_falls
                new_low = low_rises if up else low_falls
                bars[-1] = Candle(high if new_high else last.high, low if new_low else last.low,
                                  day if new_high else last.high_at, day if new_low else last.low_at, last.start, day)
                return None
        bars.append(Candle(high, low, day, day, day, day))
        if len(bars) < 3:
            return None
        left, center, right = bars[-3:]
        if strict_below(center.high,min(left.high,right.high)) and strict_below(center.low,min(left.low,right.low)):
            hit = Pivot("bottom", len(bars)-1, center.low, center.low_at, day)
        elif strict_below(max(left.high,right.high),center.high) and strict_below(max(left.low,right.low),center.low):
            hit = Pivot("top", len(bars)-1, center.high, center.high_at, day)
        else:
            return None
        self.events.append(hit)
        return hit

    def snapshot(self):
        return tuple(self.bars), tuple(self.events)


@dataclass(frozen=True)
class StructureEvent:
    pivot: Pivot
    supersedes_id: str | None


class Structure:
    def __init__(self):
        self.sealed, self.events = [], []
        self.active = None

    def step(self, pivot, atr):
        old = self.active
        same = old is not None and old.kind == pivot.kind
        if same and not (strict_below(old.price,pivot.price) if pivot.kind == "top" else strict_below(pivot.price,old.price)):
            return None
        previous = (self.sealed[-1] if self.sealed else None) if same else old
        if previous and (not finite(atr) or pivot.center_k - previous.center_k < 4
                         or strict_below(abs(pivot.price - previous.price),1.5 * atr)):
            return None
        if old is not None and not same:
            self.sealed.append(old)
        self.active = pivot
        event = StructureEvent(pivot, old.event_id if same else None)
        self.events.append(event)
        return event

    def snapshot(self):
        return (*self.sealed, self.active) if self.active else ()

    def diagnostic(self, close):
        tops = [p.price for p in self.snapshot() if p.kind == "top"]
        lows = [p.price for p in self.snapshot() if p.kind == "bottom"]
        if min(len(tops), len(lows)) < 2 or not finite(close):
            return dict(state="not_ready", zg=None, zd=None)
        high1, high2 = tops[-2:]
        low1, low2 = lows[-2:]
        zg, zd = min(high1, high2), max(low1, low2)
        state = "other"
        if low2 > low1 and high2 > high1 and close > zg:
            state = "T3"
        elif zg > zd and zd <= close <= zg:
            state = "T2"
        return dict(state=state, zg=zg, zd=zd)


@dataclass(frozen=True)
class AdjustedDay:
    status: str
    tr: float | None
    atr: float | None
    high: float | None = None
    close: float | None = None
    event: Pivot | None = None


class AdjustedTape:
    def __init__(self):
        self.geometry, self.structure = Geometry(), Structure()
        self.seed, self.prev, self.atr = [], None, None
        self.gap, self.day = None, None

    def step(self, day, status, high=None, low=None, close=None, factor=None):
        if self.day is not None and day <= self.day:
            raise ValueError("Adjusted tape days must strictly increase")
        self.day = day
        if status in ("suspended", "not_listed"):
            return AdjustedDay(status, None, self.atr)
        if status not in ("open", "gap"):
            raise ValueError("Unknown session status")
        if self.gap is not None:
            return AdjustedDay("blocked_after_gap", None, None)
        if (status == "gap" or not all(map(finite, (high, low, close, factor)))
                or factor <= 0 or not 0 < low <= close <= high):
            self.gap = day
            return AdjustedDay("gap", None, None)
        h, l, c = high * factor, low * factor, close * factor
        tr = h - l if self.prev is None else max(h - l, abs(h - self.prev), abs(l - self.prev))
        if self.atr is None:
            self.seed.append((h, l, c))
            if len(self.seed) == 14:
                self.atr = float(wilder_atr(*np.asarray(self.seed).T)[-1])
                self.seed.clear()
        else:
            self.atr = (13 * self.atr + tr) / 14
        self.prev = c
        event = self.geometry.step(day, h, l)
        if event:
            self.structure.step(event, self.atr)
        return AdjustedDay("open", tr, self.atr, h, c, event)


def ratchet(previous, entry_day, day, raw_events, atr):
    if day <= entry_day or not finite(atr):
        return previous
    events = (p for p in raw_events if p.kind == "bottom" and p.extreme_date > entry_day and p.confirmed_at <= day)
    latest = max(events, key=lambda p: (p.confirmed_at, p.center_k), default=None)
    return max(previous, latest.price - .3 * atr) if latest else previous


@dataclass(frozen=True)
class ExitFill:
    day: str
    price: int
    shares: int
    clipped: bool


class ExitRound:
    def __init__(self, entry_day, entry_ticks, factor, prior_atr, *, arm="fractal", etf=False):
        if arm not in ("ma60", "chandelier", "fractal"):
            raise ValueError("Unknown exit arm")
        if not finite(prior_atr) or prior_atr < 0 or not finite(factor) or min(entry_ticks, factor) <= 0:
            raise ValueError("A holding round requires a priced fill and prior ATR")
        self.entry_day, self.arm, self.etf = entry_day, arm, etf
        self.peak = entry_ticks / (1000 if etf else 100) * factor
        self.stop = self.peak - 2.5 * prior_atr
        self.triggered_at = None

    def close(self, day, close, atr, raw_events, high, *, signed_exit=False):
        if self.triggered_at or day < self.entry_day:
            return self.triggered_at
        if self.arm == "ma60":
            hit = signed_exit
        elif not finite(close):
            return None
        elif self.arm == "chandelier":
            self.peak = max(self.peak, high)
            if finite(atr):
                self.stop = self.peak - 2.5 * atr
            hit = finite(atr) and strict_below(close,self.stop)
        else:
            self.stop = ratchet(self.stop, self.entry_day, day, raw_events, atr)
            hit = strict_below(close,self.stop)
        if hit:
            self.triggered_at = day
        return self.triggered_at

    def sell(self, day, sellable_shares, opening, lower, adv, *, opened):
        if (not self.triggered_at or day <= self.triggered_at or not opened or sellable_shares <= 0
                or not opening or (lower and opening <= lower)):
            return None
        price = execution_price(opening, lower or None, sell=True, mode=SLIP_TICK)
        size, hit = clip_order(sellable_shares, price, adv, etf=self.etf)
        return ExitFill(day, price, size, hit) if size else None


def research_lock(evidence, inputs):
    record = dict(research_id=RESEARCH_ID, version=VERSION, spans={"IS": list(IS), "OOS": list(OOS)},
                  capital=CAPITAL, draws=200, block_sessions=20, alpha=.05, seed=SEED,
                  contrasts=["A_Q_increment", "C1_unlock_vs_bond", "C2_fractal_vs_ma60"],
                  primary="net", risk="calmar", tail="upper", correction="Holm by metric",
                  rules=dict(roe_anchor_days=210, industry_shrinkage=5, weights=[.5,.5],
                             valuation_clock="18:00+08:00", erp_window=1260, erp_minimum=252,
                             erp_threshold=[4,5], erp_retreat=.98, structural_gap=4, structural_amplitude=1.5,
                             wilder_atr=14, initial_atr_multiple=2.5, bottom_atr_multiple=.3,
                             structure_price_rel_tol=PRICE_REL_TOL),
                  evidence=evidence, inputs=inputs)
    return record | {"lock_sha256": sha256(canonical(record)).hexdigest()}


def open_oos_once(registry, lock, expected, output, evaluate):
    raw = {k: v for k, v in lock.items() if k != "lock_sha256"}
    if (lock != expected or lock.get("research_id") != RESEARCH_ID
            or lock.get("lock_sha256") != sha256(canonical(raw)).hexdigest()
            or not lock.get("evidence", {}).get("admitted")):
        raise ValueError("Invalid or unadmitted research lock")
    registry.mkdir(parents=True, exist_ok=True)
    marker = registry / f"{RESEARCH_ID}.json"
    try:
        with marker.open("xb") as stream:
            stream.write(canonical(dict(research_id=RESEARCH_ID, lock_sha256=lock["lock_sha256"],
                                        opened_at=datetime.now(timezone.utc).isoformat(), output=str(output.resolve()))))
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise ValueError("Historical OOS already opened for this research ID") from exc
    return evaluate()

