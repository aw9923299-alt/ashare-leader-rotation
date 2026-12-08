"""Fixed-lot, next-open Micro-CTA research replay on real contracts."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import isfinite

from research.cn_futures.cta_backtest import (
    CAMPAIGNS, WARMUP, Fill, Position, executable, score, transaction, trend_score,
)
from research.cn_futures.products import ALL_PRODUCT_SPECS

MODELS = ("M1_TSMOM", "M2_TSMOM_CARRY", "M3_TSMOM_CARRY_WSR_HALF")
LONG_FIXED = "LONG_FIXED"
TIERS = {"TIER_1LOT_K4": (4, 1), "TIER_2LOT_K3": (3, 2)}
ENTRY, RETAIN, ADD = .45, .20, 1.25
SINGLE_LOT_CAP, BUCKET_CAP, MARGIN_CAP, LEVERAGE_CAP = .45, 2, .30, 2.
LIMIT_COUNTERS = ("missing_limit_orders", "official_lock_orders", "unavailable_open_orders")


@dataclass(frozen=True)
class Contract:
    code: str
    expiry: date


@dataclass(frozen=True)
class Target:
    strength: float
    lots: int


@dataclass
class MicroBook:
    capital: float
    buckets: dict
    slots: int
    equity: float = field(init=False)
    positions: dict = field(default_factory=dict)
    fills: list = field(default_factory=list)
    daily: list = field(default_factory=list)
    rejected_orders: list = field(default_factory=list)
    blocked_orders: int = 0
    missing_limit_orders: int = 0
    official_lock_orders: int = 0
    unavailable_open_orders: int = 0

    def __post_init__(self):
        self.equity = float(self.capital)

    def post(self, product, amount, pnl):
        self.equity = round(self.equity + amount, 2)
        bucket = self.buckets[product]
        pnl[bucket] = round(pnl[bucket] + amount, 2)

    def mark(self, day, quotes, pnl, *, at_open):
        for product, holding in self.positions.items():
            quote = quotes.get(holding.contract)
            price = (quote.open if at_open else quote.settle) if quote else None
            valid = price is not None and isfinite(price) and price > 0
            if at_open and not valid:
                continue  # Keep the last settlement for exposure until a new mark exists.
            if not valid or quote.multiplier != holding.multiplier:
                raise ValueError(f"{day} {holding.contract}: invalid held-contract mark")
            self.post(product, round(holding.lots * (price - holding.mark) * holding.multiplier, 2), pnl)
            holding.mark = price

    def exposure(self):
        margin = gross = 0.
        for product, holding in self.positions.items():
            notional = abs(holding.lots) * holding.mark * holding.multiplier
            gross += notional
            margin += notional * ALL_PRODUCT_SPECS[product].margin_rate
        return margin, gross

    def try_order(self, day, product, code, quote, lots, reason):
        before = [getattr(self, key) for key in LIMIT_COUNTERS]
        if executable(self, quote, lots):
            return True
        self.rejected_orders.append(dict(day=day, product=product, contract=code, lots=lots, reason=reason,
                                         gates=[key for key, prior in zip(LIMIT_COUNTERS, before, strict=True)
                                                if getattr(self, key) != prior]))
        return False

    def fill(self, day, product, code, quote, lots, reason, pnl):
        fee, slip, price = transaction(product, quote, lots, spec=ALL_PRODUCT_SPECS[product])
        self.fills.append(Fill(day, product, code, lots, quote.open, price, fee, slip, reason))
        self.post(product, -fee - slip, pnl)
        held = self.positions.get(product)
        new_lots = (held.lots if held else 0) + lots
        if new_lots:
            # Volatility is unused by the fixed-lot book.
            self.positions[product] = Position(code, new_lots, quote.open, quote.multiplier, 0.)
        else:
            del self.positions[product]


def within_caps(equity, margin, gross):
    return equity > 0 and margin <= MARGIN_CAP * equity + 1e-8 and gross <= LEVERAGE_CAP * equity + 1e-8


def ranked_targets(signals, streak, book, model, lot_limit):
    candidates = []
    for product, signal in signals.items():
        if product not in book.buckets or streak[product] < WARMUP:
            continue
        value = (1. if trend_score(signal) is not None else None) if model == LONG_FIXED else score(
            signal, CAMPAIGNS[MODELS.index(model)], cash_settled=ALL_PRODUCT_SPECS[product].cash_settled)
        if value is None:
            continue
        value = round(value, 12)
        held = book.positions.get(product)
        threshold = RETAIN if held and held.lots * value > 0 else ENTRY
        if abs(value) >= threshold:
            lots = lot_limit if abs(value) >= ADD else 1
            candidates.append((product, Target(abs(value), lots if value > 0 else -lots)))
    targets, counts = {}, Counter()
    for product, target in sorted(candidates, key=lambda item: (-item[1].strength, item[0])):
        if len(targets) == book.slots:
            break
        bucket = book.buckets[product]
        if counts[bucket] < BUCKET_CAP:
            targets[product] = target
            counts[bucket] += 1
    return targets


def admit_addition(book, product, quote, lots):
    per_lot = quote.open * quote.multiplier
    if per_lot > SINGLE_LOT_CAP * book.equity:
        return 0
    if product not in book.positions:
        bucket_count = sum(book.buckets[p] == book.buckets[product] for p in book.positions)
        if len(book.positions) >= book.slots or bucket_count >= BUCKET_CAP:
            return 0
    margin, gross = book.exposure()
    sign = 1 if lots > 0 else -1
    for amount in range(abs(lots), 0, -1):
        fee, slip, _ = transaction(product, quote, sign * amount, spec=ALL_PRODUCT_SPECS[product])
        added_gross = amount * per_lot
        added_margin = added_gross * ALL_PRODUCT_SPECS[product].margin_rate
        if within_caps(round(book.equity - fee - slip, 2), margin + added_margin, gross + added_gross):
            return sign * amount
    return 0


def trim_open(book, day, quotes, pnl):
    trimmed = set()
    margin, gross = book.exposure()
    if within_caps(book.equity, margin, gross):
        return trimmed
    ordered = sorted(book.positions, key=lambda p: (
        -abs(book.positions[p].lots) * book.positions[p].mark * book.positions[p].multiplier, p))
    for product in ordered:
        held = book.positions[product]
        quote = quotes.get(held.contract)
        side = -1 if held.lots > 0 else 1
        if not book.try_order(day, product, held.contract, quote, side, "risk_trim"):
            continue
        per_lot = held.mark * held.multiplier
        per_margin = per_lot * ALL_PRODUCT_SPECS[product].margin_rate
        for amount in range(1, abs(held.lots) + 1):
            fee, slip, _ = transaction(product, quote, side * amount, spec=ALL_PRODUCT_SPECS[product])
            if within_caps(round(book.equity - fee - slip, 2), margin - amount * per_margin, gross - amount * per_lot):
                break
        book.fill(day, product, held.contract, quote, side * amount, "risk_trim", pnl)
        trimmed.add(product)
        margin, gross = book.exposure()
        if within_caps(book.equity, margin, gross):
            return trimmed
    raise ValueError(f"{day}: hard margin/leverage constraint cannot be met at the open")


def execute_open(book, day, following, routes, contracts, quotes, targets, pending, pnl):
    trimmed = trim_open(book, day, quotes, pnl)
    pending.difference_update(trimmed)
    entries = []
    for product in sorted(pending | book.positions.keys()):
        held = book.positions.get(product)
        desired = targets[product].lots if product in targets and product in pending else held.lots if held else 0
        if product in pending and product not in targets:
            desired = 0
        old = contracts[held.contract] if held else None
        if old and old.expiry <= day:
            raise ValueError(f"{day} {old.code}: held contract reached expiry")
        urgent = bool(old and old.expiry <= following)
        route = [contract for contract in routes.get(product, ()) if contract.expiry > following]
        if held:
            route = [contract for contract in route if contract == old or contract.expiry > old.expiry]
        new = route[0] if route else old if not urgent else None
        if held and product not in pending and new == old:
            continue
        roll = bool(held and new != old)
        reason = "expiry_roll" if urgent else "roll" if roll and desired else "weekly"
        old_lots = held.lots if held else 0
        retained = 0
        if held and not roll and old_lots * desired > 0:
            retained = min(abs(old_lots), abs(desired)) * (1 if old_lots > 0 else -1)
        close_lots, open_lots = retained - old_lots, desired - retained
        if close_lots and not book.try_order(day, product, old.code, quotes.get(old.code), close_lots, reason):
            if urgent:
                raise ValueError(f"{day} {old.code}: executable pre-expiry exit unavailable")
            continue
        # Defer normal same-side rolls if the new leg is blocked. The last
        # pre-expiry session requires an exit even when the next leg is blocked.
        new_quote = quotes.get(new.code) if new else None
        if roll and not urgent and old_lots * desired > 0 and new and (
                not book.try_order(day, product, new.code, new_quote, open_lots, reason)):
            continue
        if close_lots:
            book.fill(day, product, old.code, quotes[old.code], close_lots, reason, pnl)
        if open_lots and new and (product not in trimmed or held):
            strength = targets[product].strength if product in targets else 0.
            already_checked = roll and not urgent and old_lots * desired > 0
            entries.append((strength, product, new, new_quote, open_lots, reason, already_checked))
        elif not open_lots or product not in targets:
            pending.discard(product)
        if held and not new and desired and product in targets and product not in trimmed:
            pending.add(product)
    for _, product, contract, quote, lots, reason, already_checked in sorted(
            entries, key=lambda row: (-row[0], row[1])):
        if not already_checked and not book.try_order(day, product, contract.code, quote, lots, reason):
            pending.add(product)
            continue
        if addition := admit_addition(book, product, quote, lots):
            book.fill(day, product, contract.code, quote, addition, reason, pnl)
        pending.discard(product)
    return book.exposure()


def replay(days, signals, tape, weekly, *, start, model, tier, capital, buckets, routes, contracts, following):
    """Use morning routes from prior OI and weekly targets from the prior close."""
    if model not in (*MODELS, LONG_FIXED) or tier not in TIERS or not isfinite(capital) or capital <= 0:
        raise ValueError("Invalid Micro-CTA candidate")
    slots, lot_limit = TIERS[tier]
    book = MicroBook(capital, {p: bucket for bucket, products in buckets.items() for p in products}, slots)
    targets, pending, streak = {}, set(), dict.fromkeys(book.buckets, 0)
    for day in days:
        today = signals.get(day, {})
        if day >= start:
            pnl, quotes = defaultdict(float), tape.get(day, {})
            before_fills, before_rejects = len(book.fills), len(book.rejected_orders)
            before_counts = {key: getattr(book, key) for key in LIMIT_COUNTERS}
            next_day = following.get(day, day + timedelta(days=1))
            book.mark(day, quotes, pnl, at_open=True)
            margin_open, gross_open = execute_open(
                book, day, next_day, routes.get(day, {}), contracts, quotes, targets, pending, pnl)
            open_equity = book.equity
            if not within_caps(open_equity, margin_open, gross_open):
                raise ValueError(f"{day}: hard margin/leverage constraint violated after opening trades")
            book.mark(day, quotes, pnl, at_open=False)
            margin, gross = book.exposure()
            if not within_caps(book.equity, margin, gross):
                raise ValueError(f"{day}: hard margin/leverage constraint violated at settlement")
            book.daily.append(dict(
                day=day, equity=book.equity, margin=margin, margin_ratio=margin / book.equity,
                gross_notional=gross, leverage=gross / book.equity, active_slots=len(book.positions),
                open_equity=open_equity, open_margin=margin_open, open_gross_notional=gross_open,
                bucket_pnl=dict(pnl), positions={p: (h.contract, h.lots) for p, h in book.positions.items()},
                fills=book.fills[before_fills:], rejected_orders=book.rejected_orders[before_rejects:],
                **{key: getattr(book, key) - value for key, value in before_counts.items()}))
        for product in book.buckets:
            observed = today.get(product)
            streak[product] = streak[product] + 1 if observed and observed.settle is not None else 0
        if day in weekly and day >= start:
            targets = ranked_targets(today, streak, book, model, lot_limit)
            pending = set(targets) | book.positions.keys()
    return book
