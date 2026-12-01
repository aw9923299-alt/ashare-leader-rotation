"""USDT ETF channel research with explicit execution, settlement and PIT inputs."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal, ROUND_DOWN
from math import floor, sqrt
from statistics import stdev

import numpy as np
import pyarrow as pa

from research.lake.us_equity_schema import NY, rth_close

ETF_POOL = ("QQQ","SPY","SMH","XLE","XLV","EEM","GLD","TLT")
INITIAL = Decimal("10000")
ZERO = Decimal(0)
NOTIONAL_STEP = Decimal("0.000000000001")


def dec(value):
    return Decimal(str(value))


@dataclass(frozen=True)
class Frictions:
    fee_rate: Decimal = Decimal(".001")
    fee_floor: Decimal = Decimal(".35")
    slippage: Decimal = Decimal(".0005")
    minimum_order: Decimal = Decimal("5")
    minimum_rebalance: Decimal = Decimal("350")
    dividend_tax: Decimal = Decimal(".30")

    def fee(self, notional):
        return max(self.fee_floor,self.fee_rate*notional)

    def max_affordable_notional(self,cash):
        scaled = min(cash-self.fee_floor,cash/(1+self.fee_rate))
        return max(ZERO,scaled.quantize(NOTIONAL_STEP,rounding=ROUND_DOWN))


IDEAL = Frictions(fee_rate=ZERO,fee_floor=ZERO,slippage=ZERO,dividend_tax=ZERO)


@dataclass
class Account:
    rules: Frictions = field(default_factory=Frictions)
    cash: Decimal = INITIAL
    positions: dict = field(default_factory=dict)
    unsettled_queue: dict = field(default_factory=lambda:defaultdict(Decimal))
    dividend_queue: dict = field(default_factory=lambda:defaultdict(Decimal))
    ledger: list = field(default_factory=list)

    def release(self,index):
        self.cash += self.unsettled_queue.pop(index,ZERO)+self.dividend_queue.pop(index,ZERO)

    def equity(self,prices):
        return (self.cash+sum(self.unsettled_queue.values())+sum(self.dividend_queue.values())
                +sum(shares*dec(prices[s]) for s,shares in self.positions.items()))

    def buy(self,index,symbol,raw,desired,*,rebalance=True):
        price = dec(raw)*(1+self.rules.slippage)
        size = min(dec(desired),self.rules.max_affordable_notional(self.cash))
        minimum = self.rules.minimum_rebalance if rebalance else self.rules.minimum_order
        if size<max(minimum,self.rules.minimum_order):
            return ZERO
        fee = self.rules.fee(size)
        shares = size/price
        self.cash -= size+fee
        assert self.cash>=0
        self.positions[symbol] = self.positions.get(symbol,ZERO)+shares
        self.ledger.append((index,symbol,"buy",shares,price,size,fee))
        return shares

    def sell(self,index,symbol,raw,shares,*,exit_position=False):
        owned = self.positions.get(symbol,ZERO)
        shares = owned if exit_position else min(owned,dec(shares))
        if shares<=0:
            return ZERO
        price = dec(raw)*(1-self.rules.slippage)
        size = shares*price
        minimum = self.rules.minimum_order if exit_position else self.rules.minimum_rebalance
        if size<max(minimum,self.rules.minimum_order):
            return ZERO
        fee = self.rules.fee(size)
        self.unsettled_queue[index+1] += size-fee
        if shares==owned:
            self.positions.pop(symbol)
        else:
            self.positions[symbol] -= shares
        self.ledger.append((index,symbol,"sell",shares,price,size,fee))
        return shares

    def corporate_actions(self,index,splits,dividends):
        for code,old,new in splits:
            if code in self.positions:
                self.positions[code] *= dec(new)/dec(old)
        for code,amount in dividends:
            if code not in self.positions:
                continue
            gross = self.positions[code]*dec(amount)
            withheld = gross*self.rules.dividend_tax
            self.dividend_queue[index+5] += gross-withheld
            self.ledger.append((index,code,"dividend",self.positions[code],dec(amount),gross,withheld))


@dataclass
class Tape:
    days: list
    close: dict
    history: dict
    signal: dict
    sell: dict
    buy: dict
    splits: dict
    dividends: dict
    execution_granularity: str


def _momenta(days,index,history,signal,held,symbols):
    """Intraday signal observation plus completed daily total-return history."""
    scores,vols = {},{}
    if index<126:
        return scores,vols
    for code in symbols:
        current = signal.get(code)
        previous = [history[days[index-lag]].get(code) for lag in (21,63,126)]
        series = [history[d].get(code) for d in days[index-63:index]]+[current]
        if current is None or any(x is None or x<=0 for x in previous+series):
            continue
        weights = (.25,.40,.35)
        score = sum(w*(current/p-1) for w,p in zip(weights,previous,strict=True))
        vol = stdev(b/a-1 for a,b in zip(series[:-1],series[1:],strict=True))
        if score>0 and vol>0:
            scores[code],vols[code] = score,vol
    ranking = sorted(scores,key=lambda code:(-scores[code],code))
    selected = [c for c in ranking[:4] if c in held]
    selected.extend(c for c in ranking if c not in selected)
    selected = selected[:3]
    inverse = {code: 1/vols[code] for code in selected}
    total = sum(inverse.values())
    return {code:dec(v/total*len(selected)/3) for code,v in inverse.items()},vols


def load_tape(conn,start,end,symbols=ETF_POOL,*,execution="auto"):
    if start>end or execution not in {"auto","minute","daily_proxy"} or "SPY" not in symbols:
        raise ValueError("Invalid tape selection")
    daily = conn.execute("""
        SELECT d.symbol,d.trading_date,d.open,d.close,d.close/f.p_total
        FROM v_us_selected_1d d JOIN v_us_daily_pit_factors f USING (symbol,trading_date)
        WHERE d.symbol IN (SELECT unnest(?::VARCHAR[])) AND d.trading_date<=?
        ORDER BY d.trading_date,d.symbol
    """,[list(symbols),end]).fetchall()
    close,history,buy = defaultdict(dict),defaultdict(dict),defaultdict(dict)
    for code,day,o,c,tr in daily:
        close[day][code],history[day][code],buy[day][code] = c,tr,o
    days = sorted(d for d in close if "SPY" in close[d])
    active = [d for d in days if start<=d<=end]
    if not active or any(set(close[d])!=set(symbols) for d in active):
        raise ValueError("Incomplete ETF daily study coverage")
    has_minutes = bool(conn.execute("""
        SELECT 1 FROM v_us_selected_1m
        WHERE trading_date BETWEEN ? AND ? AND symbol IN (SELECT unnest(?::VARCHAR[])) LIMIT 1
    """,[start,end,list(symbols)]).fetchone())
    granular = "minute" if execution=="minute" or execution=="auto" and has_minutes else "daily_proxy"
    if granular=="daily_proxy":
        signal,sell = history,close
    else:
        signal,sell,buy = defaultdict(dict),defaultdict(dict),defaultdict(dict)
        wanted = []
        for current in active:
            closetime = rth_close(current)
            clocks = {"buy":time(9,35),"mark":time(12,59) if closetime==time(13) else time(15,59)}
            if closetime==time(16):
                clocks.update(signal=time(15,45),sell=time(15,50))
            wanted.extend(dict(trading_date=current,kind=kind,ts_utc=datetime.combine(current,t,NY).astimezone(timezone.utc))
                          for kind,t in clocks.items())
        phase21_clocks = pa.Table.from_pylist(wanted)
        rows = conn.execute("""
            SELECT c.trading_date,c.kind,b.symbol,b.open,b.close,b.close/f.p_total
            FROM phase21_clocks c JOIN v_us_selected_1m b USING (trading_date,ts_utc)
            JOIN v_us_daily_pit_factors f USING (trading_date,symbol)
            WHERE b.symbol IN (SELECT unnest(?::VARCHAR[])) AND b.session=1 AND b.volume>0
        """,[list(symbols)]).fetchall()
        marks = defaultdict(dict)
        for current,kind,code,o,c,tr in rows:
            matrix,value = {"signal":(signal,tr),"sell":(sell,o),"buy":(buy,o),"mark":(marks,c)}[kind]
            matrix[current][code] = value
        for row in wanted:
            current,kind = row["trading_date"],row["kind"]
            matrix = {"signal":signal,"sell":sell,"buy":buy,"mark":marks}[kind]
            if set(matrix[current])!=set(symbols):
                raise ValueError(f"Missing executable SIP observations at {current} {kind}")
        close.update(marks)
    splits,dividends = defaultdict(list),defaultdict(list)
    for current,code,old,new in conn.execute(
            "SELECT ex_date,symbol,split_from,split_to FROM v_us_selected_splits WHERE ex_date BETWEEN ? AND ? "
            "AND symbol IN (SELECT unnest(?::VARCHAR[])) ORDER BY ex_date,event_id",[start,end,list(symbols)]).fetchall():
        splits[current].append((code,old,new))
    for current,code,amount in conn.execute(
            "SELECT ex_date,symbol,cash_amount FROM v_us_selected_dividends WHERE ex_date BETWEEN ? AND ? "
            "AND symbol IN (SELECT unnest(?::VARCHAR[])) ORDER BY ex_date,event_id",[start,end,list(symbols)]).fetchall():
        dividends[current].append((code,amount))
    if (set(splits)|set(dividends))-set(active):
        raise ValueError("Corporate action ex-date lacks a matching ETF session")
    return Tape(days,close,history,signal,sell,buy,splits,dividends,granular)


def period(current,frequency):
    if frequency=="monthly":
        return current.year,current.month
    if frequency=="biweekly":
        return floor((current-date(1970,1,5)).days/14)
    raise ValueError("Unknown rebalance frequency")


def scheduled_signals(tape,frequency):
    """Use the market session calendar, with no scheduling on a final truncated period."""
    planned = set()
    last = None
    for current,next_session in zip(tape.days,tape.days[1:]):
        if tape.signal.get(current) and tape.sell.get(current):
            last = current
        if period(current,frequency)!=period(next_session,frequency):
            if last is not None:
                planned.add(last)
            last = None
    return planned


def replay(tape,start,end,*,rules=None,strategy="momentum",frequency="monthly",symbols=ETF_POOL):
    if strategy not in {"momentum","equal_weight","spy_hold"}:
        raise ValueError("Unknown ETF strategy")
    account = Account(rules or Frictions())
    schedule = scheduled_signals(tape,frequency)
    pending = None
    equity = []
    for i,current in enumerate(tape.days):
        if current<start:
            continue
        if current>end:
            break
        account.release(i)
        account.corporate_actions(i,tape.splits[current],tape.dividends[current])
        if not equity and strategy in {"equal_weight","spy_hold"}:
            pending = ({"SPY":Decimal(1)} if strategy=="spy_hold" else
                       {s:Decimal(1)/len(symbols) for s in symbols})
        if pending is not None:
            prices = tape.buy[current]
            opening_nav = account.equity(prices)
            deficits = {s:max(ZERO,opening_nav*w-account.positions.get(s,ZERO)*dec(prices[s]))
                        for s,w in pending.items()}
            budget = account.cash
            total = sum(deficits.values())
            for s in sorted(pending,key=lambda symbol:(-deficits[symbol],symbol)):
                amount = deficits[s] * min(Decimal(1),budget/total) if total else ZERO
                account.buy(i,s,prices[s],amount,rebalance=bool(equity))
            pending = None
        if current in schedule and strategy!="spy_hold":
            if strategy=="momentum":
                desired,_ = _momenta(tape.days,i,tape.history,tape.signal[current],account.positions,symbols)
            else:
                desired = {s:Decimal(1)/len(symbols) for s in symbols}
            prices = tape.sell[current]
            nav = account.equity(prices)
            for s,shares in tuple(account.positions.items()):
                raw = dec(prices[s])
                wanted = desired.get(s,ZERO)*nav/raw
                if wanted<shares:
                    account.sell(i,s,prices[s],shares-wanted,exit_position=(s not in desired))
            pending = desired
        equity.append((current,float(account.equity(tape.close[current]))))
    if not equity:
        raise ValueError("Empty replay date span")
    return equity,account


def statistics(days,returns):
    returns = np.asarray(returns,dtype=float)
    curve = np.r_[1.0,np.cumprod(1+returns)]
    duration = max((days[-1]-days[0]).days,1)
    cagr = float(curve[-1]**(365.25/duration)-1)
    dd = float(np.min(curve/np.maximum.accumulate(curve)-1))
    sd = float(returns.std(ddof=1)) if len(returns)>1 else 0.0
    return dict(cagr=cagr,max_drawdown=dd,calmar=cagr/-dd if dd else None,
                sharpe=float(returns.mean()/sd*sqrt(252)) if sd else None, sessions=len(returns),
                total_return=float(curve[-1]-1))


def paired_placebo(days,candidate,baseline,*,draws=200,block=20,seed=21020):
    """Paired block label exchanges for the one-sided Calmar lift."""
    a,b = np.asarray(candidate),np.asarray(baseline)
    if len(a)!=len(b) or len(a)!=len(days) or not len(a) or block<1 or draws<1:
        raise ValueError("Invalid paired date alignment")
    def difference(x,y):
        ax,by = statistics(days,x)["calmar"],statistics(days,y)["calmar"]
        return None if ax is None or by is None else ax-by
    actual = difference(a,b)
    rng = np.random.default_rng(seed)
    sample = []
    for _ in range(draws):
        swapped = np.repeat(rng.integers(0,2,size=(len(a)+block-1)//block),block)[:len(a)].astype(bool)
        sample.append(difference(np.where(swapped,b,a),np.where(swapped,a,b)))
    p = None if actual is None or None in sample else (1+sum(x>=actual-1e-12 for x in sample))/(draws+1)
    return dict(observed_calmar_lift=actual,p_upper=p,draws=draws,block_sessions=block,null_lifts=sample)
