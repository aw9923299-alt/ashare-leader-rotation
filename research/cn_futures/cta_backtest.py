"""Phase 24 paper CTA. Signals use the continuous series and fills use the contract tape."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from math import ceil, floor, isfinite, sqrt

from research.cn_futures.products import ALL_PRODUCT_SPECS, MACRO_CTA_BUCKETS, PRODUCT_SPECS, VOL_SESSIONS

CAMPAIGNS = ("C1_TSMOM", "C2_TSMOM_CARRY", "C3_WSR_RESONANCE_HALF", "C4_WSR_RESONANCE_VETO")
DECOMPOSITION = {
    "LONG_FIXED": ("long", "fixed"),
    "LONG_SCALED": ("long", "scaled"),
    "TSMOM_FIXED": ("tsmom", "fixed"),
    "TSMOM_SCALED": ("tsmom", "scaled"),
}
TARGET_VOLS = (.10, .12)
CARRY_SCALE = .15
BUCKET = {product: name for name, products in MACRO_CTA_BUCKETS.items() for product in products}
BUCKET_CAP, MARGIN_CAP, LIGHT_CAP = .30, .40, .45
WARMUP = 65
CAPITALS = (2_000_000, 450_000)


@dataclass(frozen=True)
class Signal:
    contract: str
    settle: float | None
    multiplier: float | None
    ret20: float | None = None
    ret60: float | None = None
    vol20: float | None = None
    vol60: float | None = None
    carry: float | None = None
    destock: float | None = None
    roll: bool = False


@dataclass(frozen=True)
class Quote:
    open: float | None
    settle: float
    multiplier: float
    expiry: date
    up_limit: float | None
    down_limit: float | None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    pre_settle: float | None = None


@dataclass(frozen=True)
class Target:
    risk: float
    volatility: float

    def lots(self, equity, quote):
        size = floor(equity * abs(self.risk) / (quote.open * quote.multiplier * self.volatility))
        return size if self.risk >= 0 else -size


FLAT = Target(0, 1)


@dataclass
class Position:
    contract: str
    lots: int
    mark: float
    multiplier: float
    volatility: float


@dataclass(frozen=True)
class Fill:
    day: date
    product: str
    contract: str
    lots: int
    open: float
    price: float
    fee: float
    slippage: float
    reason: str


@dataclass(frozen=True)
class OrderQuote:
    lots: int = 0
    price: float | None = None
    fee: float = 0.
    slippage: float = 0.
    gates: tuple[str, ...] = ()
    rejection_reason: str | None = None


@dataclass
class Book:
    capital: int
    equity: float = field(init=False)
    positions: dict = field(default_factory=dict)
    fills: list = field(default_factory=list)
    daily: list = field(default_factory=list)
    blocked_orders: int = 0
    missing_limit_orders: int = 0
    official_lock_orders: int = 0
    unavailable_open_orders: int = 0
    slippage_limit_orders: int = 0
    rejected_orders: list = field(default_factory=list)

    def __post_init__(self):
        self.equity = float(self.capital)

    def mark_to(self, quotes, pnl, *, at_open):
        for product, holding in self.positions.items():
            quote = quotes.get(holding.contract)
            price = quote.open if quote and at_open else quote.settle if quote else None
            if price is None and at_open:
                continue
            if price is None or not isfinite(price) or price <= 0 or quote.multiplier != holding.multiplier:
                raise ValueError("Invalid or missing settlement on a held real contract")
            change = round(holding.lots * (price - holding.mark) * holding.multiplier, 2)
            pnl[BUCKET[product]] = round(pnl[BUCKET[product]] + change, 2)
            self.equity = round(self.equity + change, 2)
            holding.mark = price

    def exposure(self):
        margin = 0.
        bucket_risk = defaultdict(float)
        for product, holding in self.positions.items():
            notional = abs(holding.lots) * holding.mark * holding.multiplier
            margin += notional * PRODUCT_SPECS[product].margin_rate
            bucket_risk[BUCKET[product]] += notional * holding.volatility
        return margin, bucket_risk

    def fill(self, day, product, contract, quote, lots, volatility, reason, pnl):
        order = checked_order(self, day, product, contract, quote, lots, reason)
        if not order.lots:
            return
        self.fills.append(Fill(day, product, contract, lots, quote.open, order.price, order.fee, order.slippage, reason))
        cost = order.fee + order.slippage
        self.equity = round(self.equity - cost, 2)
        pnl[BUCKET[product]] = round(pnl[BUCKET[product]] - cost, 2)
        new_lots = lots + (self.positions[product].lots if product in self.positions else 0)
        if new_lots:
            self.positions[product] = Position(contract, new_lots, quote.open, quote.multiplier, volatility)
        else:
            self.positions.pop(product)


def clip(value):
    return min(2., max(-2., value))


def trend_score(signal):
    if any(value is None or not isfinite(value) for value in
           (signal.ret20, signal.ret60, signal.vol20, signal.vol60)) or min(signal.vol20, signal.vol60) <= 0:
        return None
    # The panel annualizes daily volatility on 242 sessions. Convert it to
    # each return horizon before taking the dimensionless ratio.
    trend20 = clip(signal.ret20 / (signal.vol20 * sqrt(20 / VOL_SESSIONS)))
    trend60 = clip(signal.ret60 / (signal.vol60 * sqrt(60 / VOL_SESSIONS)))
    return .5 * (trend20 + trend60)


def carry_score(annual_carry):
    # An annual spread of 15% is one score unit. Both inputs to the blend
    # are dimensionless and clipped to [-2, 2].
    return clip(annual_carry / CARRY_SCALE) if annual_carry is not None and isfinite(annual_carry) else None


def score(signal, campaign, *, cash_settled=False):
    momentum = trend_score(signal)
    if momentum is None:
        return None
    if campaign == CAMPAIGNS[0]:
        return momentum
    carry = carry_score(signal.carry)
    combined = .65 * momentum + .35 * carry if carry is not None else momentum
    destock = signal.destock
    if not cash_settled and destock is not None and isfinite(destock) and combined * destock < 0:
        if campaign == CAMPAIGNS[2]:
            return combined * .5
        if campaign == CAMPAIGNS[3] and abs(destock) >= .10:
            return 0.
    return combined


def allocate(signals, streak, campaign, target_vol, capital, equity, products):
    scores = {}
    comparison = DECOMPOSITION.get(campaign)
    for product in products:
        signal = signals.get(product)
        if signal is None or streak[product] < WARMUP or not signal.settle or not signal.multiplier:
            continue
        if capital == CAPITALS[1] and signal.settle * signal.multiplier > equity * LIGHT_CAP:
            continue
        if comparison:
            momentum = trend_score(signal)
            if momentum is None:
                continue
            direction, sizing = comparison
            side = 1 if direction == "long" else (momentum > 0) - (momentum < 0)
            # Express a unit notional target as annualized risk for the shared
            # sizing and bucket caps. The scaled cell instead targets equal risk.
            risk = side * (signal.vol60 if sizing == "fixed" else target_vol)
        else:
            composite = score(signal, campaign, cash_settled=PRODUCT_SPECS[product].cash_settled)
            if composite is None:
                continue
            risk = target_vol * composite / 2
        scores[product] = (risk, signal.vol60)
    budgets = defaultdict(float)
    for product, (risk, _) in scores.items():
        budgets[BUCKET[product]] += abs(risk) / len(scores)
    targets = {}
    for product, (risk, vol) in scores.items():
        bucket_budget = budgets[BUCKET[product]]
        scale = min(1., BUCKET_CAP * target_vol / bucket_budget) if bucket_budget else 1.
        targets[product] = Target(risk * scale / len(scores), vol)
    return targets


def has_opening_limits(quote):
    return quote is not None and all(
        value is not None and isfinite(value) for value in (quote.up_limit, quote.down_limit)
    ) and 0 < quote.down_limit < quote.up_limit


def opening_rejections(quote, side):
    has_limits = has_opening_limits(quote)
    if not quote or quote.open is None or not isfinite(quote.open) or quote.open <= 0:
        return ("unavailable_open_orders",) if has_limits else ("missing_limit_orders", "unavailable_open_orders")
    if not has_limits or not quote.down_limit <= quote.open <= quote.up_limit:
        return ("missing_limit_orders",)
    if (side > 0 and quote.open == quote.up_limit) or (side < 0 and quote.open == quote.down_limit):
        return ("official_lock_orders",)
    return ()


def quote_order(product, quote, lots, *, spec=None):
    """Quote a real contract at two adverse ticks. Only legal fills incur costs."""
    if not lots:
        raise ValueError("An order requires nonzero lots")
    if gates := opening_rejections(quote, lots):
        return OrderQuote(gates=gates)
    spec = ALL_PRODUCT_SPECS[product] if spec is None else spec
    # Decimal ticks preserve equality with an inclusive price limit for fractional ticks.
    offset = 2 * Decimal(str(spec.tick_size))
    price = float(Decimal(str(quote.open)) + (offset if lots > 0 else -offset))
    if not quote.down_limit <= price <= quote.up_limit:
        return OrderQuote(gates=("slippage_limit_orders",), rejection_reason="slippage_out_of_limit_band")
    return OrderQuote(lots, price, round(abs(lots) * price * quote.multiplier * spec.fee_rate, 2),
                      round(abs(lots) * quote.multiplier * float(offset), 2))


def transaction(product, quote, lots, *, spec=None):
    order = quote_order(product, quote, lots, spec=spec)
    if not order.lots:
        raise ValueError(f"Cannot price rejected order: {', '.join(order.gates)}")
    return order.fee, order.slippage, order.price


def record_gates(book, gates):
    if gates:
        book.blocked_orders += 1
        for key in gates:
            setattr(book, key, getattr(book, key) + 1)


def executable(book, quote, side):
    """Historical opening-evidence check. Order execution also needs the product tick size."""
    gates = opening_rejections(quote, side)
    record_gates(book, gates)
    return not gates


def checked_order(book, day, product, code, quote, lots, reason, *, size_known=True):
    order = quote_order(product, quote, lots)
    if order.gates:
        record_gates(book, order.gates)
        book.rejected_orders.append(dict(day=day, product=product, contract=code, lots=lots if size_known else None,
                                         side="buy" if lots > 0 else "sell", reason=reason,
                                         gates=list(order.gates), rejection_reason=order.rejection_reason,
                                         filled_lots=order.lots,
                                         fee=order.fee, slippage=order.slippage))
    return order


def max_addition(book, product, quote, direction, volatility, target_vol):
    margin, risk = book.exposure()
    fee, slip, _ = transaction(product, quote, direction)
    per_lot = quote.open * quote.multiplier
    margin_room = (MARGIN_CAP * book.equity - margin) / (per_lot * PRODUCT_SPECS[product].margin_rate + MARGIN_CAP * (fee + slip))
    bucket_limit = BUCKET_CAP * target_vol
    bucket_room = (bucket_limit * book.equity - risk[BUCKET[product]]) / (per_lot * volatility + bucket_limit * (fee + slip))
    total_room = (target_vol * book.equity - sum(risk.values())) / (
        per_lot * volatility + target_vol * (fee + slip))
    return max(0, floor(min(margin_room, bucket_room, total_room) + 1e-12))


def execute_open(book, day, signals, quotes, pending, rolls, target_vol, pnl):
    entries = []
    for product in sorted(pending):
        target = pending[product]
        signal = signals.get(product)
        holding = book.positions.get(product)
        if holding and target is not FLAT:
            holding.volatility = target.volatility
        if not holding and not target.risk:
            pending.pop(product)
            continue
        contract = rolls.get(product) or (signal.contract if signal else None)
        if not contract:
            continue
        new_quote = quotes.get(contract)
        reason = "roll" if product in rolls else "weekly"
        if holding and holding.contract != contract and product not in rolls:
            continue
        if target.risk and (not new_quote or new_quote.open is None or not isfinite(new_quote.open) or new_quote.open <= 0):
            checked_order(book, day, product, contract, new_quote, 1 if target.risk > 0 else -1, reason,
                          size_known=False)
            continue
        desired = target.lots(book.equity, new_quote) if target.risk else 0
        if book.capital == CAPITALS[1] and desired and new_quote.open * new_quote.multiplier > book.equity * LIGHT_CAP:
            desired = 0
        old_lots = holding.lots if holding else 0
        same_side = holding and holding.contract == contract and old_lots * desired > 0
        retained = (min(abs(old_lots), abs(desired)) * (1 if old_lots > 0 else -1)) if same_side else 0
        close_lots, open_lots = retained - old_lots, desired - retained
        old_quote = quotes.get(holding.contract) if holding else None
        if close_lots and not checked_order(book, day, product, holding.contract, old_quote, close_lots, reason).lots:
            continue
        if open_lots and not checked_order(book, day, product, contract, new_quote, open_lots, reason).lots:
            continue
        if close_lots:
            book.fill(day, product, holding.contract, old_quote, close_lots, holding.volatility, reason, pnl)
        if open_lots:
            entries.append((product, contract, new_quote, open_lots, target.volatility, reason))
        pending.pop(product)
        rolls.pop(product, None)
    for product, contract, quote, lots, vol, reason in entries:
        sign = 1 if lots > 0 else -1
        add = min(abs(lots), max_addition(book, product, quote, sign, vol, target_vol))
        if add:
            book.fill(day, product, contract, quote, sign * add, vol, reason, pnl)


def enforce_open_margin(book, day, quotes, pnl):
    margin, _ = book.exposure()
    if margin <= MARGIN_CAP * book.equity:
        return
    for product, position in sorted(book.positions.items(), key=lambda item: -abs(item[1].lots) * item[1].mark * item[1].multiplier):
        quote = quotes.get(position.contract)
        direction = -1 if position.lots > 0 else 1
        order = checked_order(book, day, product, position.contract, quote, direction, "margin")
        if not order.lots:
            continue
        capacity = (quote.open * position.multiplier * PRODUCT_SPECS[product].margin_rate
                    - MARGIN_CAP * (order.fee + order.slippage))
        if capacity > 0:
            trim = min(abs(position.lots), ceil((margin - MARGIN_CAP * book.equity) / capacity))
            book.fill(day, product, position.contract, quote, direction * trim, position.volatility, "margin", pnl)
            margin, _ = book.exposure()
            if margin <= MARGIN_CAP * book.equity + 1e-8:
                return
    raise ValueError("The hard 40% margin constraint cannot be met at the open")


def replay(days, signals, tape, weekly, *, start, campaign, target_vol, capital, products=tuple(BUCKET),
           listing_days=None):
    """Use pre-start history solely for warm-up. Never schedule from the tape's future."""
    if campaign not in (*CAMPAIGNS, *DECOMPOSITION) or target_vol not in TARGET_VOLS or capital <= 0:
        raise ValueError("Invalid CTA candidate")
    book = Book(capital)
    prior_target, pending, rolls = {}, {}, {}
    listing_days = {} if listing_days is None else listing_days
    streak = dict.fromkeys(products, 0)
    for day in days:
        today = signals.get(day, {})
        first_listings = listing_days.get(day, ())
        for product in first_listings:
            if any(product in state for state in (today, book.positions, pending, rolls)):
                raise ValueError(f"First listing has signal or order state: {day} {product}")
        for product in products:
            observed = today.get(product)
            streak[product] = streak[product] + 1 if observed and observed.settle is not None else 0
        if day < start:
            continue
        pnl = defaultdict(float)
        quotes = tape.get(day, {})
        book.mark_to(quotes, pnl, at_open=True)
        execute_open(book, day, today, quotes, pending, rolls, target_vol, pnl)
        enforce_open_margin(book, day, quotes, pnl)
        book.mark_to(quotes, pnl, at_open=False)
        if any(quotes[holding.contract].expiry <= day for holding in book.positions.values()):
            raise ValueError("A held real contract reached expiry before an executable exit")
        margin, risk = book.exposure()
        if book.equity <= 0 or margin > MARGIN_CAP * book.equity + 1e-8:
            raise ValueError("The hard 40% margin constraint cannot be met at settlement")
        book.daily.append(dict(day=day, equity=book.equity, margin=margin,
                               bucket_risk=dict(risk), bucket_pnl=dict(pnl)))
        if day in weekly:
            prior_target = allocate(today, streak, campaign, target_vol, capital, book.equity, products)
            for product in first_listings:
                if product in prior_target:
                    raise ValueError(f"First listing has signal or order state: {day} {product}")
            for product in prior_target.keys() | book.positions.keys() | pending.keys():
                target = prior_target.get(product, FLAT)
                observed = today.get(product)
                if target is FLAT and observed and observed.vol60 is not None and (
                        isfinite(observed.vol60) and observed.vol60 > 0):
                    target = Target(0, observed.vol60)
                pending[product] = target
        for product, holding in book.positions.items():
            current = today.get(product)
            if current and current.roll and current.contract != holding.contract:
                rolls[product] = current.contract
                pending.setdefault(product, prior_target.get(product, FLAT))
    return book
