"""Forward-only adapters for the signed PR43 stock ledger and swap proposal rules."""
from collections import Counter, defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import json
from math import floor, isfinite
from types import SimpleNamespace

from engine import rounded
from research.v2.frictions import Distribution, Lot, Position, SLIP_TICK, affordable, dividend_tax_rate, execution_price, fees
from research.v2.phase10_factors import StockBook
from research.v2.phase25_turnover_attribution import SLOTS, UNIFORM_COST, choose_targets
from research.v2.unified_book import Account, Settings, STOCK, allocate_shares, targets

ARMS = ("B", "C", "H", "U")
CAPITAL = 450_000


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


def gate_decisions(old, new, cost, tick):
    valid = all(x is not None and isfinite(x) for x in (old,new,cost,tick))
    advantage = new-old if valid else None
    return {"B":True,"C":bool(valid and advantage > cost),"H":False,
            "U":bool(valid and advantage > UNIFORM_COST),"F":bool(valid and advantage > cost-tick)}


def plan_targets(branch, ranking, expected, prices, execution_day, arm, *, signal_day=None, period=0):
    """Take the original candidate and proposal order, then compare gates on each identical pair."""
    if arm not in ARMS:
        raise ValueError("Unknown return arm")
    codes = sorted(set(ranking) | branch.account.positions[STOCK].keys())
    number = {c:i for i,c in enumerate(codes)}
    held = {number[c]:p for c,p in branch.account.positions[STOCK].items()}
    rank = [number[c] for c in ranking]
    marks = [prices.get(c,0) for c in codes]
    if any(marks[i] <= 0 for i in rank):
        raise ValueError("Eligible rank has a missing or nonpositive signal close")
    forecast = {number[c]:float(e) for c,e in expected.items() if c in number and e is not None and isfinite(e)}
    budget = branch.nav // SLOTS
    if budget <= 0:
        rank = []
    baseline,_ = choose_targets(rank,held,marks,budget,execution_day,"NO_GATE",{})
    _, pairs = choose_targets(rank,held,marks,budget,execution_day,"ORIGINAL_COST",forecast)
    chosen = list(baseline)
    eligible = set(rank)
    forced = sorted(codes[i] for i in held if i not in eligible)
    cause = {c:"forced_exit" for c in forced}
    decision = dict(signal=signal_day, period=period, pre_state_sha256=branch.fingerprint(),
                    forced_exits=forced, proposals=[], chosen=[])
    for row in pairs:
        i,j = row["old"],row["new"]
        old,new = codes[i],codes[j]
        costs = row["cost"] if row["cost"] is not None else float("inf")
        tick = row["tick_cost"] if row["tick_cost"] is not None else float("inf")
        verdicts = gate_decisions(forecast.get(i),forecast.get(j),costs,tick)
        if not verdicts[arm]:
            chosen[chosen.index(j)] = i
        else:
            cause.update({old:"optional",new:"optional"})
        quantity = affordable(marks[j]+1,budget,budget//marks[j],execution_day,etf=False,transfer=True)
        decision["proposals"].append(dict(old=old,new=new,advantage=row["advantage"],cost=row["cost"],tick=row["tick_cost"],
                                         fees_only=costs-tick if isfinite(costs) else None,
                                         cost_unaffordable=not quantity,new_shares=quantity,old_shares=held[i].shares,
                                         budget_cents=budget,old_close_cents=marks[i],new_close_cents=marks[j],
                                         reciprocal_price_per_cent=1/marks[i]+1/marks[j],allow=verdicts))
    selected = [codes[c] for c in chosen]
    for code in selected:
        cause.setdefault(code,"rebalance" if number[code] in held else "vacancy")
    for i in held:
        if i not in chosen:
            cause.setdefault(codes[i],"rebalance_exit")
    branch.schedule(selected,prices,signal_day or execution_day,period,cause=cause)
    return decision | {"chosen":selected}


class DayRows:
    def __init__(self, index, values, *, earlier=None):
        self.index, self.values, self.earlier = index, values, earlier or {}

    def __getitem__(self, key):
        if isinstance(key,tuple):
            index,code = key
            return self[index][code]
        return self.values if key == self.index else self.earlier[key]


class DayAxis:
    def __init__(self, index, day):
        self.index, self.day = index, day

    def __len__(self):
        return self.index + 1

    def __getitem__(self, index):
        if index == self.index:
            return self.day
        if 0 <= index < self.index:
            return "0001-01-01"
        raise IndexError(index)


def distribution_key(event):
    code, notice = event["code"], event.get("event_id")
    return canonical([code, "id", notice] if notice else
                     [code, "dates", event["record_date"], event["ex_date"]]).decode().strip()


def validate_record_dates(day):
    seen = set()
    for event in day.get("actions", ()):
        record, ex = event.get("record_date"), event.get("ex_date")
        try:
            valid = (date.fromisoformat(record).isoformat() == record
                     and date.fromisoformat(ex).isoformat() == ex == day["day"] and record < ex)
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("Missing or inconsistent record-date/ex-date evidence")
        key = distribution_key(event)
        if key in seen:
            raise ValueError("Duplicate company action entitlement")
        seen.add(key)


def day_market(day):
    """Supply one authenticated exchange session using stable session and security IDs."""
    i = day["index"]
    quotes = day["quotes"]
    codes = {c:c for c in quotes}
    validate_record_dates(day)
    due = {day["day"]:i}
    for event in day.get("actions", ()):
        if event["code"] not in quotes:
            raise ValueError("Company action lacks a current reference quote")
        for key in ("pay","share"):
            if key+"_date" in event:
                due[event[key+"_date"]] = event[key+"_index"]
    previous_open, previous_marks, terminal = defaultdict(dict),defaultdict(dict),{}
    for row in day.get("terminal", ()):
        c,j = row["code"],row["last_index"]
        previous_open[j][c] = True
        previous_marks[j][c] = row["last_close_cents"]
        if j == i and (not quotes[c]["opened"] or quotes[c]["close_cents"] != row["last_close_cents"]):
            raise ValueError("Terminal value differs from the current signed close")
        due[row["last_day"]] = j
        terminal[c] = {"delisting":{"last_open":row["last_day"]}}
    opened = {c:q["opened"] for c,q in quotes.items()}
    close = {c:q["close_cents"] for c,q in quotes.items()}
    opening = {c:q["open_cents"] for c,q in quotes.items()}
    audit = {c:dict(q) for c,q in quotes.items()}

    def field(name):
        return {c:q[name] for c,q in quotes.items()}

    def rows(mapping):
        return DayRows(i,mapping),DayRows(i,{})

    record = [(r["code"],r["notice_id"]) for r in day.get("transfer_records",())]
    transfer = [(r["code"],r) for r in day.get("transfer_credits",())]
    stock = SimpleNamespace(codes=codes,terminal={i:tuple(terminal)},panel={"corporate_actions":terminal},
                            events={}, record_date_actions=day.get("actions", ()),
                            session=due.__getitem__, transfer_records={i:record},
                            transfer_credit={i:transfer}, opened=DayRows(i,opened,earlier=previous_open),
                            marks=DayRows(i,close,earlier=previous_marks))
    buyable = {c:q["opened"] and (not q["upper_cents"] or q["open_cents"] < q["upper_cents"]) for c,q in quotes.items()}
    sellable = {c:q["opened"] and (not q["lower_cents"] or q["open_cents"] > q["lower_cents"]) for c,q in quotes.items()}
    return SimpleNamespace(days=DayAxis(i,day["day"]),ordinals={i:date.fromisoformat(day["day"]).toordinal()},
                           stock=stock,etf=SimpleNamespace(events={}),open_ticks=rows(opening),
                           close_ticks=rows(close), upper=rows(field("upper_cents")),lower=rows(field("lower_cents")),
                           buyable=rows(buyable),sellable=rows(sellable),adv=rows(field("adv_cents")),
                           member=DayRows(i,field("member")),month_end={i} if day["month_end"] else set(), quotes=audit)


@dataclass
class RecordDates:
    # Closing session coverage includes flat accounts. Store lot inventories only when they change.
    closes: list = field(default_factory=list)
    changes: dict = field(default_factory=dict)
    sales: dict = field(default_factory=dict)
    processed: dict = field(default_factory=dict)
    next_id: int = 0

    def close(self, day, positions):
        if self.closes and day <= self.closes[-1]:
            raise ValueError("Record-date closing inventories must be appended in session order")
        self.closes.append(day)
        for code in sorted(positions.keys() | self.changes.keys()):
            inventory = []
            if code in positions:
                for lot in positions[code].lots:
                    if lot.record_id is None:
                        lot.record_id = self.next_id
                        self.next_id += 1
                    inventory.append([lot.record_id, lot.bought, lot.shares])
            changes = self.changes.setdefault(code, [])
            if not changes or changes[-1][1] != inventory:
                changes.append([day, inventory])

    def apply(self, account, stock, index):
        planned = []
        for event in stock.record_date_actions:
            code, day = event["code"], event["record_date"]
            key = distribution_key(event)
            terms = digest([event.get(k) for k in ("record_date", "ex_date", "cash_per_share", "bonus",
                                                   "pay_date", "pay_index", "share_date", "share_index")])
            if key in self.processed:
                if self.processed[key] != terms:
                    raise ValueError("Conflicting terms for previously registered distribution")
                continue
            if day not in self.closes:
                raise ValueError(f"Missing record-date closing inventory: {code} {day}")
            lots = next((items for end, items in reversed(self.changes.get(code, ())) if end <= day), ())
            planned.append((key, terms, event, lots))
        # Allocate every cash entitlement before resizing any shared lot on the same ex date.
        for _, _, event, lots in planned:
            if lots and event.get("cash_per_share"):
                self.claim(account, stock, event, lots)
        for key, terms, event, lots in planned:
            if lots and event.get("bonus"):
                self.credit_shares(account, stock, index, event, lots)
            self.processed[key] = terms

    def claim(self, account, stock, event, lots):
        code, per_share = event["code"], event["cash_per_share"]
        payment = Distribution(stock.session(event["pay_date"]), rounded(sum(n for _, _, n in lots) * per_share * 100))
        if account.settings.real:
            # Apply the original FIFO disposal fractions and round tax once per actual sale.
            basis = {k: n * per_share * 100 for k, _, n in lots}
            bought = {k: day for k, day, _ in lots}
            cutoff = date.fromisoformat(event["record_date"]).toordinal()
            for sold, allocations in self.sales.get(code, ()):
                if sold <= cutoff:
                    continue
                liability = 0.
                for k, n, before in allocations:
                    if k not in basis:
                        continue
                    part = basis.pop(k) if n == before else basis[k] * n / before
                    if n != before:
                        basis[k] -= part
                    liability += part * dividend_tax_rate(sold - bought[k])
                payment.deferred_tax_cents += rounded(liability)
            pos = account.positions[STOCK].get(code)
            for lot in pos.lots if pos else ():
                if lot.record_id in basis:
                    lot.dividends[payment] = basis.pop(lot.record_id)
            if basis:
                raise ValueError(f"Missing FIFO disposal evidence for distribution: {code} {event['record_date']}")
        account.add_receivable(STOCK, code, payment)

    def credit_shares(self, account, stock, index, event, lots):
        sizes = [n for _, _, n in lots]
        total = floor(sum(sizes) * event["bonus"] + 1e-9)
        if not total:
            return
        eligible = stock.session(event["share_date"])
        pos = account.position(STOCK, event["code"])
        current = {lot.record_id: lot for lot in pos.lots}
        for (key, bought, _), shares in zip(lots, allocate_shares(sizes, total), strict=True):
            if not shares:
                continue
            lot = current.get(key)
            if lot is None:
                lot = pos.buy(bought, shares, locked=True)
            else:
                pos.resize_lot(lot, lot.shares + shares, lock_bonus=True)
            account.pending_shares[eligible].append((pos, lot, shares))
            if account.settings.bonus_face_tax and pos.taxable:
                lot.dividends[Distribution(index, 0, paid=True)] = 100 * shares


def account_snapshot(account):
    """Write the object graph with stable IDs for shared tax and locked-lot references."""
    objects, positions, payment_ids, payments = {}, [], {}, []

    def payment_id(payment):
        if payment not in payment_ids:
            payment_ids[payment] = len(payments)
            payments.append(vars(payment).copy())
        return payment_ids[payment]

    def pos_id(pos):
        if pos not in objects:
            objects[pos] = len(positions)
            positions.append(dict(taxable=pos.taxable,shares=pos.shares,locked=pos.locked,
                                  lots=[dict(bought=l.bought,shares=l.shares,locked=l.locked,
                                             dividends=[[payment_id(p),v] for p,v in l.dividends.items()],
                                             **({"record_id":l.record_id} if l.record_id is not None else {}))
                                        for l in pos.lots]))
        return objects[pos]

    owned = [{c:pos_id(p) for c,p in sorted(group.items())} for group in account.positions]
    # Terminal settlement already sold these locked shares. Their scheduled unlock is a no-op.
    pending_shares = {str(i):[[pos_id(p),list(p.lots).index(l),n] for p,l,n in rows
                              if p not in account.settled_positions]
                      for i,rows in sorted(account.pending_shares.items())}
    pending_cash = {str(i):[[s,payment_id(p)] for s,p in rows] for i,rows in sorted(account.pending_cash.items())}
    # Detached settled objects with no remaining unlock reference can no longer affect execution.
    settled = sorted(objects[p] for p in account.settled_positions if p in objects)
    snapshot = dict(cash=account.cash,initial=account.initial,virtual=account.virtual.copy(),
                receivable=account.receivable.copy(),flow=account.total_flows,
                pnl=[[s,c,v] for (s,c),v in sorted(account.pnl.items())],
                stats=dict(account.stats), owned=owned,positions=positions,payments=payments,
                pending_shares=pending_shares,pending_cash=pending_cash,settled=settled,
                recorded=[[c,n,[[b,q] for b,q in lots]] for (c,n),lots in sorted(account.recorded.items())])
    if account.record_dates is not None:
        snapshot["record_dates"] = deepcopy(vars(account.record_dates))
    return snapshot


def unmarshal_account(state, settings):
    payments = [Distribution(**p) for p in state["payments"]]
    objects = []
    for record in state["positions"]:
        p = Position(taxable=record["taxable"])
        p.shares,p.locked = record["shares"],record["locked"]
        p.lots = deque(Lot(row["bought"],row["shares"],row["locked"],
                           {payments[k]:v for k,v in row["dividends"]}, row.get("record_id")) for row in record["lots"])
        objects.append(p)
    account = Account(state["initial"],settings,detail=True)
    account.cash,account.virtual,account.receivable = state["cash"],state["virtual"].copy(),state["receivable"].copy()
    account.total_flows = state["flow"]
    account.pnl = Counter({(s,c):v for s,c,v in state["pnl"]})
    account.stats = Counter(state["stats"])
    account.positions = tuple({c:objects[p] for c,p in group.items()} for group in state["owned"])
    account.pending_shares = defaultdict(list,{int(i):[(objects[p],objects[p].lots[l],n) for p,l,n in rows]
                                               for i,rows in state["pending_shares"].items()})
    account.pending_cash = defaultdict(list,{int(i):[(s,payments[p]) for s,p in rows] for i,rows in state["pending_cash"].items()})
    account.settled_positions = {objects[p] for p in state["settled"]}
    account.recorded = {(c,n):[(b,q) for b,q in lots] for c,n,lots in state["recorded"]}
    if state.get("record_dates") is not None:
        account.record_dates = RecordDates(**deepcopy(state["record_dates"]))
    return account


def stock_settings():
    return Settings("C3",slip=SLIP_TICK,real=True)


def mutable_ids(value):
    seen = set()

    def walk(node):
        if isinstance(node,tuple):
            for item in node:
                walk(item)
            return
        if not isinstance(node,(dict, list, set, deque, Branch, Account, Position, Lot, Distribution, RecordDates)):
            return
        if id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node,dict):
            for key,item in node.items():
                walk(key)
                walk(item)
        elif isinstance(node,(list,set,deque)):
            for item in node:
                walk(item)
        else:
            walk(vars(node))

    walk(value)
    return seen


@dataclass
class Branch:
    account: Account = field(default_factory=lambda:Account(CAPITAL*100,stock_settings(),detail=True))
    pending: set = field(default_factory=set)
    chosen: tuple = ()
    plan: dict = field(default_factory=dict)
    cause: dict = field(default_factory=dict)
    signal: str | None = None
    signal_period: int = 0
    nav: int = CAPITAL*100
    queued: dict | None = None
    last_marks: dict = field(default_factory=dict)

    def record_close(self, day):
        if self.account.record_dates is None:
            self.account.record_dates = RecordDates()
        self.account.record_dates.close(day, self.account.positions[STOCK])

    def snapshot(self):
        return dict(account=account_snapshot(self.account),pending=sorted(self.pending),chosen=list(self.chosen),
                    plan={c:list(p) for c,p in self.plan.items()},cause=self.cause.copy(),signal=self.signal,
                    signal_period=self.signal_period,nav=self.nav,queued=deepcopy(self.queued),last_marks=self.last_marks.copy())

    @classmethod
    def restore(cls, state):
        return cls(account=unmarshal_account(state["account"],stock_settings()),pending=set(state["pending"]),
                   chosen=tuple(state["chosen"]),plan={c:tuple(p) for c,p in state["plan"].items()},
                   cause=state["cause"].copy(),signal=state["signal"],signal_period=state["signal_period"],
                   nav=state["nav"],queued=deepcopy(state["queued"]),last_marks=state["last_marks"].copy())

    def fingerprint(self):
        return digest(self.snapshot())

    def fork(self):
        clone = deepcopy(self)
        if clone.fingerprint() != self.fingerprint() or mutable_ids(clone) & mutable_ids(self):
            raise ValueError("Branch lost complete account state")
        return clone

    def schedule(self, chosen, prices, signal_day, period, *, cause):
        budget = self.nav // SLOTS
        plan = {}
        for c in chosen:
            mark = prices[c]
            price = execution_price(mark,None,sell=False,mode=SLIP_TICK)
            plan[c] = budget,affordable(price,budget,budget//price,signal_day,etf=False,transfer=True)
        self.queued = dict(chosen=list(chosen),plan={c:list(v) for c,v in plan.items()},
                           signal=signal_day,period=period,cause=cause.copy())

    def execute(self, day, market=None):
        i = day["index"]
        market = market if market is not None else day_market(day)
        book = StockBook(market,(day["day"],day["day"]),CAPITAL,3,detail=True)
        book.account = account = self.account
        if account.record_dates and account.record_dates.closes and day["day"] <= account.record_dates.closes[-1]:
            raise ValueError("Forward account already closed this session or a later session")
        account.fills = []
        open_before = book.equity(i,close=False)
        contribution = Counter({c:p.shares*(market.quotes[c]["open_cents"]-self.last_marks.get(c,market.quotes[c]["open_cents"]))
                                for c,p in book.positions.items()})
        original_cash, original_receivable = account.cash,sum(account.receivable)
        tax_start = account.stats["dividend_tax_cents"]
        book.begin(i)
        open_after = book.equity(i,close=False)
        # Opening equity already nets deferred dividend tax paid with a distribution.
        opening_tax = account.stats["dividend_tax_cents"] - tax_start
        gross_corporate = open_after - open_before + opening_tax
        actions = dict(cash_cents=account.cash-original_cash,receivable_cents=sum(account.receivable)-original_receivable,
                       delta_marked_at_open=open_after-open_before, events=day.get("actions",[]),
                       transfer_credits=day.get("transfer_credits",[]),transfer_records=day.get("transfer_records",[]))
        cancelled = []
        if self.queued is not None:
            plan = self.queued
            self.chosen,self.plan = tuple(plan["chosen"]),{c:tuple(v) for c,v in plan["plan"].items()}
            self.signal,self.signal_period,self.cause = plan["signal"],plan["period"],plan["cause"].copy()
            pending = set(self.chosen) | book.positions.keys()
            cancelled = sorted(self.pending-pending)
            self.pending = pending
            self.queued = None
        attempts = dict.fromkeys(sorted(self.pending))
        for c in attempts:
            position = book.positions.get(c)
            attempts[c] = dict(code=c,held_before=position.shares if position else 0,
                               locked_before=position.locked if position else 0,signal=self.signal,
                               cause=self.cause.get(c,"rebalance_exit"),target_shares=self.plan.get(c,(0,0))[1])
        buy_blockers = {}
        if self.pending:
            buy_blockers = targets(account,market,i,(self.pending,set()),(self.chosen,()),(open_after,0),(SLOTS,1),self.plan)
        book.finish(i,self.pending)
        fills, fees_total, slip_total, terminal_total = [],0,0,0
        for raw in account.fills:
            fill = raw.copy()
            c,n,sell = fill["code"],fill["shares"],fill["sell"]
            ref = market.quotes[c]["open_cents"]
            gross = fill["gross_cents"]
            commission,stamp,transfer = fees(gross,day["day"],sell=sell,etf=False,transfer=True)
            if fill["settlement"]:
                commission = min(commission,gross-stamp-transfer)
                terminal_total += gross-ref*n
                contribution[c] += gross-ref*n
            slip = 0 if fill["settlement"] else ((ref*n-gross) if sell else (gross-ref*n))
            fees_total += commission+stamp+transfer
            slip_total += slip
            fill.update(cause="terminal" if fill["settlement"] else self.cause.get(c,"rebalance_exit"),
                        signal=self.signal,signal_period=self.signal_period,reference_price=fill["price"] if fill["settlement"] else ref,
                        commission_cents=commission,stamp_cents=stamp,slippage_cents=slip)
            fills.append(fill)
        for c, row in attempts.items():
            traded = [f for f in fills if f["code"] == c and not f["settlement"]]
            quote = market.quotes[c]
            row["filled_shares"] = sum(f["shares"] for f in traded)
            row["pending"] = c in self.pending
            if traded:
                row["outcome"] = "partial" if row["pending"] else "filled"
            elif c in buy_blockers:
                row["outcome"] = buy_blockers[c]
            elif not quote["opened"]:
                row["outcome"] = "suspended"
            elif c in self.chosen and quote["upper_cents"] and quote["open_cents"] >= quote["upper_cents"]:
                row["outcome"] = "upper_limit"
            elif row["held_before"] and quote["lower_cents"] and quote["open_cents"] <= quote["lower_cents"]:
                row["outcome"] = "lower_limit"
            elif row["locked_before"] and row["held_before"] == row["locked_before"]:
                row["outcome"] = "locked"
            else:
                row["outcome"] = "deferred_budget_lot_or_capacity" if row["pending"] else "no_order_needed"
        holdings = {c:p.shares for c,p in sorted(book.positions.items())}
        close_moves = {c:n*(market.quotes[c]["close_cents"]-market.quotes[c]["open_cents"]) for c,n in holdings.items()}
        contribution.update(close_moves)
        close_move = terminal_total + sum(close_moves.values())
        self.last_marks = {c:market.quotes[c]["close_cents"] for c in holdings}
        tax = account.stats["dividend_tax_cents"]-tax_start
        mark_move = open_before-self.nav + close_move
        new = book.nav[-1]
        bridge = dict(reference_market_cents=mark_move,corporate_at_open_cents=gross_corporate,
                      fees_cents=fees_total,dividend_tax_cents=tax,slippage_cents=slip_total)
        explained = mark_move + gross_corporate - fees_total - tax - slip_total
        if explained != new-self.nav:
            raise ValueError(f"Cent bridge failed at {day['day']}: {explained} != {new-self.nav}")
        prior,self.nav = self.nav,new
        self.record_close(day["day"])
        account.fills = []
        return dict(prior_nav_cents=prior,nav_cents=new,cash_cents=account.cash,receivable_cents=sum(account.receivable),
                    gross_cents=book.daily_gross[-1],buy_gross_cents=sum(f["gross_cents"] for f in fills if not f["sell"]),
                    sell_gross_cents=sum(f["gross_cents"] for f in fills if f["sell"]),
                    holdings=holdings,holding_values={c:n*market.quotes[c]["close_cents"] for c,n in holdings.items()},
                    reference_security_pnl_cents=dict(contribution),pending=sorted(self.pending),
                    orders=list(attempts.values()),cancelled_orders=cancelled,fills=fills,
                    actions=actions,bridge=bridge | {"balanced":True})

