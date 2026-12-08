"""Paper account transactions. This service only writes its own WAL database."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import sqlite3
from uuid import uuid4

from fastapi import HTTPException

from research.v2 import phase15_three_pillar_observer as observer
from research.v2.frictions import SLIP_TICK, affordable, clip_order, execution_price, fees, notional
from research.v2.three_pillar_v3_stress import stress_price

from ..db import read_snapshot, rows
from ..phase26_schemas import PaperCreate
from .paper_analytics import fee_total, fifo, monthly_returns, performance, tracking
from .paper_market import CATALOG, load_market
from .wallet_service import isolated_sqlite_path


DEFAULT_COMPARISON_MODELS = ("THREE_PILLAR_V3", "THREE_PILLAR_60_40", "E4M", "DEF50", "MACRO_GNB_SHARPE_INVVOL", "C3")

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_portfolios (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, model_key TEXT NOT NULL,
    benchmark_key TEXT NOT NULL DEFAULT 'CSI300_Index',
    initial_cash_cents INTEGER NOT NULL CHECK(initial_cash_cents > 0),
    cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0), start_day TEXT NOT NULL, last_synced_day TEXT,
    auto_rebalance INTEGER NOT NULL DEFAULT 0 CHECK(auto_rebalance IN (0,1)),
    slippage_mode TEXT NOT NULL DEFAULT 'l3_2bp' CHECK(slippage_mode IN ('l3_2bp','stress_7bp')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
    is_default_suite INTEGER NOT NULL DEFAULT 0 CHECK(is_default_suite IN (0,1)),
    notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_positions (
    portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE, code TEXT NOT NULL, name TEXT NOT NULL,
    asset_class TEXT NOT NULL CHECK(asset_class IN ('stock','etf')),
    shares INTEGER NOT NULL CHECK(shares > 0), avg_cost_cents INTEGER NOT NULL CHECK(avg_cost_cents >= 0),
    updated_day TEXT NOT NULL, PRIMARY KEY(portfolio_id,code)
);
CREATE TABLE IF NOT EXISTS paper_fills (
    id TEXT PRIMARY KEY, portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE,
    trade_day TEXT NOT NULL, signal_day TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL,
    asset_class TEXT NOT NULL CHECK(asset_class IN ('stock','etf')), side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
    shares INTEGER NOT NULL CHECK(shares > 0), price_ticks INTEGER NOT NULL CHECK(price_ticks > 0),
    gross_cents INTEGER NOT NULL, commission_cents INTEGER NOT NULL, stamp_cents INTEGER NOT NULL,
    transfer_fee_cents INTEGER NOT NULL, slippage_cents INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN ('initial_build','model_signal','auto_sync','manual_override')),
    created_at TEXT NOT NULL, reference_price_ticks INTEGER NOT NULL, standard_slippage_cents INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS paper_fills_portfolio_day ON paper_fills(portfolio_id, trade_day);
CREATE TABLE IF NOT EXISTS paper_nav_daily (
    portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE, day TEXT NOT NULL,
    nav_cents INTEGER NOT NULL, cash_cents INTEGER NOT NULL, holdings_value_cents INTEGER NOT NULL,
    daily_return REAL NOT NULL, benchmark_nav_norm REAL, official_model_nav_norm REAL,
    turnover_cents INTEGER NOT NULL, holding_count INTEGER NOT NULL, weak_bond_active INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(portfolio_id,day)
);
CREATE TABLE IF NOT EXISTS paper_rebalances (
    portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE,
    signal_day TEXT NOT NULL, trade_day TEXT NOT NULL, weak_bond_active INTEGER NOT NULL,
    PRIMARY KEY(portfolio_id,signal_day)
);
"""
CSV_COLUMNS = ("id", "portfolio_id", "trade_day", "signal_day", "code", "name", "asset_class", "side", "shares",
               "price_ticks", "reference_price_ticks", "gross_cents", "commission_cents", "stamp_cents",
               "transfer_fee_cents", "slippage_cents", "reason", "created_at")
BLOCKERS = {"missing_quote": "当日开盘行情尚未入账", "suspended": "开盘停牌",
            "limit_up": "开盘涨停，无法买入", "limit_down": "开盘跌停，无法卖出",
            "below_lot": "目标差额不足一手", "insufficient_cash": "可用资金不足以完成目标订单（含费用）",
            "liquidity_cap": "订单触及前五日均成交额 1% 的上限"}
QDII = observer.NASDAQ


def paper_path(settings):
    root = settings.shadow_dir
    return isolated_sqlite_path(
        root, "paper", "paper_portfolios.sqlite3",
        (settings.database, root / "shadow_v7a.sqlite3", root / observer.FOLDER / observer.DB_NAME,
         root / "wallet/wallet_user.sqlite3"),
    )


@contextmanager
def connection(settings, *, write=False):
    path = paper_path(settings)
    if not write:
        if path.is_file():
            with read_snapshot(path) as db:
                yield db
        else:
            yield None
        return
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rwc", uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("Paper WAL unavailable")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not any(row["name"] == "is_default_suite" for row in db.execute("PRAGMA table_info(paper_portfolios)")):
                db.execute("ALTER TABLE paper_portfolios ADD COLUMN is_default_suite "
                           "INTEGER NOT NULL DEFAULT 0 CHECK(is_default_suite IN (0,1))")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS paper_default_suite_active ON paper_portfolios(model_key)
                       WHERE is_default_suite=1 AND status='active'""")
            yield db


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def account_row(db, uid):
    row = None if db is None else db.execute("SELECT * FROM paper_portfolios WHERE id=?", (uid,)).fetchone()
    if row is None:
        raise HTTPException(404, "模拟仓位不存在")
    return dict(row)


def positions(db, uid):
    return {r["code"]: r for r in rows(db, "SELECT * FROM paper_positions WHERE portfolio_id=? ORDER BY code", (uid,))}


def curve_rows(db, uid):
    return rows(db, "SELECT * FROM paper_nav_daily WHERE portfolio_id=? ORDER BY day", (uid,))


def fill_rows(db, uid):
    return rows(db, "SELECT * FROM paper_fills WHERE portfolio_id=? ORDER BY trade_day,rowid", (uid,))


def notice(codes):
    return observer.NOTICE if QDII in codes else None


def unavailable_reason(model):
    return model.reason or (None if model.latest else "暂无可核验的本地信号")


def models(settings):
    market = load_market(settings)
    result = []
    for key, (name, category, risk, desc) in CATALOG.items():
        model = market.model(key)
        latest = model.latest
        reason = unavailable_reason(model)
        result.append(dict(key=key, name=name, category=category, risk_label=risk, description=desc,
                           recommended=key == observer.V3, in_default_comparison=key in DEFAULT_COMPARISON_MODELS,
                           available=reason is None, unavailable_reason=reason,
                           latest_signal_day=latest.day if latest else None,
                           next_open_day=market.opening_day(latest) if latest else None,
                           history_start_day=model.signals[0].day if latest else None,
                           history_end_day=next(reversed(model.official), latest.day) if latest else None,
                           target_positions=[dict(code=t.code, name=t.name, asset_class=t.asset_class,
                                                  target_weight_pct=100 * t.weight) for t in latest.targets] if latest else [],
                           weak_bond_active=latest.weak_bond if latest else False, anchors=model.anchors))
    return dict(default_comparison_models=list(DEFAULT_COMPARISON_MODELS), items=result, market_http_requests=0)


def portfolio_view(db, account, market, curve=None):
    uid = account["id"]
    curve = curve if curve is not None else curve_rows(db, uid)
    latest = market.model(account["model_key"]).latest
    applied = db.execute("SELECT 1 FROM paper_rebalances WHERE portfolio_id=? AND signal_day=?",
                         (uid, latest.day)).fetchone() if latest else None
    metrics = performance(curve, account["initial_cash_cents"])
    return account | dict(nav_cents=curve[-1]["nav_cents"] if curve else account["cash_cents"],
                          is_default_suite=bool(account.get("is_default_suite", 0)),
                          total_return_pct=metrics["total_return_pct"], max_drawdown_pct=metrics["max_drawdown_pct"],
                          pending_rebalance=bool(account["status"] == "active" and latest and not applied),
                          qdii_premium_notice=notice({p["code"] for p in positions(db, uid).values()} |
                                                     ({t.code for t in latest.targets} if latest else set())),
                          weak_bond_active=bool(latest and latest.weak_bond))


def portfolios(settings, status):
    with connection(settings) as db:
        if db is None:
            return []
        market = load_market(settings)
        sql = "SELECT * FROM paper_portfolios"
        args = ()
        if status != "all":
            sql += " WHERE status=?"
            args = (status,)
        return [portfolio_view(db, row, market) for row in rows(db, sql + " ORDER BY created_at,id", args)]


def price_ticks(value, asset_class):
    scaled = Decimal(str(value)) * (1000 if asset_class == "etf" else 100)
    ticks = int(scaled.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if ticks <= 0 or scaled != ticks:
        raise HTTPException(422, "覆写价须为正数且符合最小报价单位（股票 ¥0.01、ETF ¥0.001）")
    return ticks


def slipped(opening, limit, side, mode):
    if mode == "l3_2bp":
        return execution_price(opening, limit, sell=side == "SELL", mode=SLIP_TICK)
    return stress_price(opening, limit, sell=side == "SELL", bps=7)


def opening_mark(market, day, prior, code):
    bar = market.bar(day, code)
    return (bar.opening if bar and bar.opening else market.close(prior, code)[0]) or 0


def plan_orders(market, day, signal, held, cash, mode, overrides):
    prior = max((d for d in market.days if d < day), default=signal.day)
    targets = {t.code: t for t in signal.targets if t.weight > 0}
    union = sorted(held.keys() | targets.keys())
    marks = {code: opening_mark(market, day, prior, code) for code in union}
    nav = cash + sum(notional(marks[code], p["shares"], p["asset_class"] == "etf") for code, p in held.items())
    orders, legs, blockers = [], [], []

    def block(code, side, reason):
        blockers.append(dict(code=code, side=side, reason=reason, detail=BLOCKERS[reason]))

    for code in union:
        current, target = held.get(code), targets.get(code)
        etf = (target.asset_class if target else current["asset_class"]) == "etf"
        n = current["shares"] if current else 0
        mark = marks[code]
        bar = market.bar(day, code)
        if target and not mark:
            block(code, "BUY", "suspended" if bar else "missing_quote")
            continue
        # Position targets use the open or the last known mark for suspended instruments.
        amount = int((Decimal(nav) * Decimal(str(target.weight))).to_integral_value(ROUND_HALF_UP)) if target else 0
        unit = notional(mark, 100, etf) if mark else 0
        want = amount // unit * 100 if target else 0
        delta = want - n
        if target and unit and amount < unit and not n:
            block(code, "BUY", "below_lot")
        if delta:
            side = "SELL" if delta < 0 else "BUY"
            # Only full exits can include an odd lot.
            quantity = abs(delta) if not want else abs(delta) // 100 * 100
            name = target.name if target else current["name"]
            if quantity:
                orders.append((side, code, name, etf, quantity, bar, amount))
            else:
                block(code, side, "below_lot")

    planned_codes = {code for _, code, *_ in orders}
    if set(overrides) - planned_codes:
        raise HTTPException(422, "覆写标的须属于本次差额调仓单")

    # Cash released from all executable sells is usable before any buy.
    for side, code, name, etf, quantity, bar, target_budget in sorted(
            orders, key=lambda order: (order[0] != "SELL", -order[-1], order[1])):
        opening = bar.opening if bar else None
        if not opening:
            block(code, side, "suspended" if bar else "missing_quote")
            continue
        sell = side == "SELL"
        limit = bar.lower if sell else bar.upper
        if limit is not None and (opening <= limit if sell else opening >= limit):
            block(code, side, "limit_down" if sell else "limit_up")
            continue
        if sell and opening == 1:
            block(code, side, "limit_down")
            continue
        standard = slipped(opening, limit, side, "l3_2bp")
        price = slipped(opening, limit, side, mode)
        asset = "etf" if etf else "stock"
        if code in overrides:
            price = price_ticks(overrides[code], asset)
            if (bar.lower and price < bar.lower) or (bar.upper and price > bar.upper):
                raise HTTPException(422, f"{code} 覆写价超出当日价格限制")
        if price <= 0:
            block(code, side, "limit_down")
            continue
        quantity, clipped = clip_order(quantity, price, market.adv_cap(day, code), etf=etf)
        if clipped:
            block(code, side, "liquidity_cap")
        if not sell:
            funded = affordable(price, cash, quantity, day, etf=etf, transfer=True)
            if funded < quantity:
                block(code, side, "insufficient_cash")
            quantity = funded
        if not quantity:
            continue
        gross = notional(price, quantity, etf)
        commission, stamp, transfer = fees(gross, day, sell=sell, etf=etf, transfer=True)
        cash += (gross if sell else -gross) - commission - stamp - transfer
        opening_value = notional(opening, quantity, etf)
        direction = -1 if sell else 1
        legs.append(dict(code=code, name=name, asset_class=asset, side=side, shares=quantity, price_ticks=price,
                         reference_price_ticks=opening, gross_cents=gross, commission_cents=commission,
                         stamp_cents=stamp, transfer_fee_cents=transfer, slippage_cents=direction * (gross - opening_value),
                         standard_slippage_cents=direction * (notional(standard, quantity, etf) - opening_value)))
    assert cash >= 0
    post_nav = nav - sum(fee_total(leg) + leg["slippage_cents"] for leg in legs)
    return dict(diff_legs=legs, blockers=blockers, estimated_cash_after_cents=cash,
                estimated_idle_cash_pct=100 * cash / post_nav if post_nav > 0 else 0,
                total_fee_cents=sum(map(fee_total, legs)), total_slippage_cents=sum(leg["slippage_cents"] for leg in legs))


def apply_positions(held, legs, day):
    for leg in legs:
        code, n = leg["code"], leg["shares"]
        old = held.get(code)
        before = old["shares"] if old else 0
        if leg["side"] == "BUY":
            cost = ((old["avg_cost_cents"] * before if old else 0) + leg["gross_cents"] + fee_total(leg))
            held[code] = dict(code=code, name=leg["name"], asset_class=leg["asset_class"], shares=before + n,
                              avg_cost_cents=(cost * 2 + before + n) // (2 * (before + n)), updated_day=day)
        elif n == before:
            del held[code]
        else:
            old["shares"] -= n
            old["updated_day"] = day


def save_plan(db, account, plan, reason, overrides):
    uid, day = account["id"], plan["trade_day"]
    held = positions(db, uid)
    legs = plan["diff_legs"]
    apply_positions(held, legs, day)
    for leg in legs:
        entry = leg | dict(id=str(uuid4()), portfolio_id=uid, signal_day=plan["signal_day"], trade_day=day, created_at=now(),
                           reason="manual_override" if leg["code"] in overrides else reason)
        fields = (*CSV_COLUMNS, "standard_slippage_cents")
        db.execute(f"INSERT INTO paper_fills ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                   tuple(entry[key] for key in fields))
    for code in {leg["code"] for leg in legs}:
        if code not in held:
            db.execute("DELETE FROM paper_positions WHERE portfolio_id=? AND code=?", (uid, code))
            continue
        row = held[code]
        db.execute("""INSERT OR REPLACE INTO paper_positions
                   (portfolio_id,code,name,asset_class,shares,avg_cost_cents,updated_day) VALUES(?,?,?,?,?,?,?)""",
                   (uid, code, row["name"], row["asset_class"], row["shares"], row["avg_cost_cents"], day))
    if legs or not plan["blockers"] or reason == "auto_sync":
        db.execute("INSERT INTO paper_rebalances VALUES(?,?,?,?)", (uid, plan["signal_day"], day, plan["weak_bond_active"]))
    account["cash_cents"] = plan["estimated_cash_after_cents"]
    account["updated_at"] = now()
    db.execute("UPDATE paper_portfolios SET cash_cents=?,updated_at=? WHERE id=?",
               (account["cash_cents"], account["updated_at"], uid))


def check_model(market, key):
    model = market.model(key)
    if reason := unavailable_reason(model):
        raise HTTPException(409, reason)
    if not market.days:
        raise HTTPException(409, "暂无已入账交易日")
    return model


def build_plan(db, account, market, payload, *, signal=None, day=None):
    if account["status"] != "active":
        raise HTTPException(409, "请先恢复此模拟仓位")
    model = check_model(market, account["model_key"])
    uid = account["id"]
    if payload is not None and payload.trade_day:
        day = payload.trade_day.isoformat()
        signal = next((s for s in reversed(model.signals) if s.day < day), None)
    else:
        day = day or market.days[-1]
        signal = signal or model.latest
    if day not in market.days or day < account["start_day"]:
        raise HTTPException(422, "成交日须在建仓日至最新已入账交易日之间")
    if signal is None:
        raise HTTPException(409, "成交日前没有可用模型信号")
    last_trade = db.execute("SELECT MAX(trade_day) FROM paper_fills WHERE portfolio_id=?", (uid,)).fetchone()[0]
    if last_trade and day < last_trade:
        raise HTTPException(409, "成交日早于上一笔成交日")
    opening = market.opening_day(signal)
    held = positions(db, uid)
    result = dict(portfolio_id=uid, signal_day=signal.day, trade_day=day, next_open_day=opening,
                  qdii_premium_notice=notice(held.keys() | {t.code for t in signal.targets}),
                  weak_bond_active=signal.weak_bond)
    if db.execute("SELECT 1 FROM paper_rebalances WHERE portfolio_id=? AND signal_day=?", (uid, signal.day)).fetchone():
        raise HTTPException(409, "该信号已经处理，请等待新信号")
    if opening is None or day < opening:
        return result | dict(trade_day=None, preview_token=None, waiting_reason="等待信号后的首个交易日开盘行情入账",
                             diff_legs=[], blockers=[], estimated_cash_after_cents=account["cash_cents"],
                             estimated_idle_cash_pct=0, total_fee_cents=0, total_slippage_cents=0)
    base = plan_orders(market, day, signal, held, account["cash_cents"], account["slippage_mode"], {})
    token = sha256(json.dumps([uid, signal.day, day, account["updated_at"], sorted((p["code"], p["shares"]) for p in held.values()),
                               [(t.code, t.weight) for t in signal.targets], base], sort_keys=True).encode()).hexdigest()
    if payload and payload.preview_token and token != payload.preview_token:
        raise HTTPException(409, "信号、行情或仓位已更新，请重新生成预览")
    if payload and payload.price_overrides:
        base = plan_orders(market, day, signal, held, account["cash_cents"], account["slippage_mode"], payload.price_overrides)
    return result | base | dict(preview_token=token, waiting_reason=None)


def mark_day(db, account, market, model, day, held):
    uid = account["id"]
    values = sum(notional(market.close(day, code)[0] or 0, p["shares"], p["asset_class"] == "etf")
                 for code, p in held.items())
    nav = account["cash_cents"] + values
    prev = db.execute("SELECT nav_cents FROM paper_nav_daily WHERE portfolio_id=? AND day<? ORDER BY day DESC LIMIT 1",
                      (uid, day)).fetchone()
    base = prev[0] if prev else account["initial_cash_cents"]
    turnover, = db.execute("SELECT COALESCE(SUM(gross_cents),0) FROM paper_fills WHERE portfolio_id=? AND trade_day=?",
                           (uid, day)).fetchone()
    previous_signal = db.execute("SELECT weak_bond_active FROM paper_rebalances WHERE portfolio_id=? AND trade_day<=? "
                                 "ORDER BY trade_day DESC,signal_day DESC LIMIT 1", (uid, day)).fetchone()
    benchmark_base = next((market.benchmark[d] for d in market.days if d >= account["start_day"] and d in market.benchmark), None)
    official_base = next((value for d, value in model.official.items() if d >= account["start_day"] and value > 0), None)
    benchmark = market.benchmark.get(day)
    official = model.official.get(day)
    db.execute("INSERT OR REPLACE INTO paper_nav_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (uid, day, nav, account["cash_cents"], values, nav / base - 1 if base else 0,
                benchmark / benchmark_base if benchmark and benchmark_base else None,
                official / official_base if official and official_base else None, turnover, len(held),
                previous_signal[0] if previous_signal else 0))
    if not account["last_synced_day"] or day > account["last_synced_day"]:
        account["last_synced_day"] = day
        db.execute("UPDATE paper_portfolios SET last_synced_day=? WHERE id=?", (day, uid))


def sync_days(db, account, market, *, automatic, start, replay=False, end=None):
    model = market.model(account["model_key"])
    schedule = {market.opening_day(s): s for s in model.signals if s.day >= account["start_day"]} \
        if automatic and not model.reason else {}
    if replay:
        prior = next((s for s in reversed(model.signals) if s.day < account["start_day"]), None)
        if prior and market.opening_day(prior) == account["start_day"]:
            schedule[account["start_day"]] = prior
    filled = marked = 0
    waiting = False
    held = positions(db, account["id"])
    for day in market.days:
        if day < start:
            continue
        if end and day >= end:
            break
        signal = schedule.get(day)
        if signal and not db.execute("SELECT 1 FROM paper_rebalances WHERE portfolio_id=? AND signal_day=?",
                                     (account["id"], signal.day)).fetchone():
            plan = build_plan(db, account, market, None, signal=signal, day=day)
            if plan["trade_day"] and not any(b["reason"] == "missing_quote" for b in plan["blockers"]):
                reason = "initial_build" if replay and not held else "model_signal" if replay else "auto_sync"
                save_plan(db, account, plan, reason, {})
                filled += len(plan["diff_legs"])
                held = positions(db, account["id"])
            elif plan["trade_day"] and replay:
                raise HTTPException(409, f"{day} 缺少模型所需开盘行情，回溯未落账")
            elif plan["trade_day"]:
                # Mark to market, then retry on a later sync when the original opening quote is committed.
                schedule = {}
                waiting = True
        mark_day(db, account, market, model, day, held)
        marked += 1
    return filled, marked, waiting


def reconcile_official(db, account, model):
    covered = {day: value for day, value in model.official.items() if day >= account["start_day"] and value > 0}
    if covered:
        base = next(iter(covered.values()))
        db.executemany("""UPDATE paper_nav_daily SET official_model_nav_norm=?
                       WHERE portfolio_id=? AND day=? AND official_model_nav_norm IS NOT ?""",
                       ((value / base, account["id"], day, value / base) for day, value in covered.items()))


def portfolio_start(market, payload):
    model = check_model(market, payload.model_key)
    latest = market.days[-1]
    if payload.start_mode == "backfill":
        start = payload.start_day.isoformat() if payload.start_day else ""
        if start not in market.days or not model.signals[0].day <= start <= next(reversed(model.official), latest):
            raise HTTPException(422, "起跑日须为模型本地可用信号区间内的已入账交易日")
    else:
        if payload.start_day is not None:
            raise HTTPException(422, "前瞻建仓使用最新已入账交易日")
        start = latest
    if payload.execute_immediately and (not payload.auto_rebalance or payload.start_mode != "latest"):
        raise HTTPException(422, "立即建仓须选前瞻并启用自动调仓")
    return start


def insert_portfolio(db, market, payload, start, *, is_default_suite=False):
    ts = now()
    account = dict(id=str(uuid4()), name=payload.name, model_key=payload.model_key, benchmark_key=payload.benchmark_key,
                   initial_cash_cents=payload.initial_cash_cents, cash_cents=payload.initial_cash_cents,
                   start_day=start, last_synced_day=None, auto_rebalance=int(payload.auto_rebalance),
                   slippage_mode=payload.slippage_mode, status="active", is_default_suite=int(is_default_suite),
                   notes=payload.notes, created_at=ts, updated_at=ts)
    replay = payload.start_mode == "backfill"
    keys = tuple(account)
    db.execute(f"INSERT INTO paper_portfolios ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
               tuple(account.values()))
    execution = None
    if payload.execute_immediately:
        execution = build_plan(db, account, market, None)
        if execution["trade_day"] and not any(b["reason"] == "missing_quote" for b in execution["blockers"]):
            save_plan(db, account, execution, "initial_build", {})
    sync_days(db, account, market, automatic=replay, start=start, replay=replay)
    return account, execution


def create(settings, payload):
    market = load_market(settings)
    start = portfolio_start(market, payload)
    with connection(settings, write=True) as db:
        account, execution = insert_portfolio(db, market, payload, start)
        return dict(portfolio=portfolio_view(db, account, market), execution=execution)


def bootstrap_default(settings, payload):
    if payload.start_mode == "latest" and payload.start_day is not None:
        raise HTTPException(422, "前瞻建仓使用最新已入账交易日")
    market = load_market(settings)
    suite = {key: market.model(key) for key in DEFAULT_COMPARISON_MODELS}
    requested = payload.start_day.isoformat() if payload.start_day else None
    if requested and market.days and requested not in market.days:
        raise HTTPException(422, "起跑日须为已入账交易日")
    available = [model for model in suite.values() if unavailable_reason(model) is None]
    if payload.start_mode == "backfill":
        start = requested or max((model.signals[0].day for model in available), default=None)
    else:
        start = market.days[-1] if market.days else None
    items = []
    with connection(settings, write=True) as db:
        existing = {row["model_key"]: row["id"] for row in db.execute(
            "SELECT model_key,id FROM paper_portfolios WHERE status='active' AND is_default_suite=1")}
        for key, model in suite.items():
            if key in existing:
                items.append(dict(model_key=key, status="existing", portfolio_id=existing[key], reason=None))
                continue
            if reason := unavailable_reason(model):
                items.append(dict(model_key=key, status="skipped_unavailable", portfolio_id=None, reason=reason))
                continue
            params = PaperCreate(name=f"默认对比 · {key}", model_key=key,
                                 initial_cash_cents=payload.initial_cash_rmb * 100,
                                 start_mode=payload.start_mode, auto_rebalance=payload.auto_rebalance,
                                 slippage_mode=payload.slippage_mode,
                                 start_day=date.fromisoformat(start) if start and payload.start_mode == "backfill" else None)
            db.execute("SAVEPOINT bootstrap_item")
            try:
                day = portfolio_start(market, params)
                account, _ = insert_portfolio(db, market, params, day, is_default_suite=True)
            except HTTPException as exc:
                db.execute("ROLLBACK TO bootstrap_item")
                items.append(dict(model_key=key, status="skipped_unavailable", portfolio_id=None, reason=exc.detail))
            else:
                items.append(dict(model_key=key, status="created", portfolio_id=account["id"], reason=None))
            finally:
                db.execute("RELEASE bootstrap_item")
    return dict(created_count=sum(item["status"] == "created" for item in items),
                existing_count=sum(item["status"] == "existing" for item in items),
                skipped_count=sum(item["status"] == "skipped_unavailable" for item in items),
                items=items, start_day=start, market_http_requests=0)


def patch(settings, uid, payload):
    updates = payload.model_dump(exclude_unset=True)
    if any(value is None for value in updates.values()):
        raise HTTPException(422, "仓位设置不能置空")
    market = load_market(settings)
    with connection(settings, write=True) as db:
        account = account_row(db, uid)
        if (updates.get("status") == "active" and account["status"] == "archived" and account["is_default_suite"]
                and db.execute("SELECT 1 FROM paper_portfolios WHERE model_key=? AND is_default_suite=1 AND status='active'",
                               (account["model_key"],)).fetchone()):
            raise HTTPException(409, "该模型已有一个活跃默认对比仓位")
        if updates:
            updates["updated_at"] = now()
            db.execute("UPDATE paper_portfolios SET " + ",".join(key + "=?" for key in updates) + " WHERE id=?",
                       (*updates.values(), uid))
            account.update(updates)
        return dict(portfolio=portfolio_view(db, account, market))


def delete(settings, uid):
    with connection(settings, write=True) as db:
        account_row(db, uid)
        db.execute("DELETE FROM paper_portfolios WHERE id=?", (uid,))
    return dict(id=uid)


def rebalance(settings, uid, payload, *, execute):
    market = load_market(settings)
    with connection(settings, write=execute) as db:
        account = account_row(db, uid)
        plan = build_plan(db, account, market, payload)
        if execute:
            day = plan["trade_day"]
            if not day:
                raise HTTPException(409, plan["waiting_reason"])
            if any(b["reason"] == "missing_quote" for b in plan["blockers"]):
                raise HTTPException(409, "部分标的开盘行情尚未入账，请同步后重新预览")
            started = db.execute("SELECT 1 FROM paper_fills WHERE portfolio_id=? LIMIT 1", (uid,)).fetchone()
            if plan["diff_legs"] or not plan["blockers"]:
                previous = account["last_synced_day"] or account["start_day"]
                gap = next((d for d in market.days if previous < d < day), None)
                if gap:
                    sync_days(db, account, market, automatic=False, start=gap, end=day)
                save_plan(db, account, plan, "model_signal" if started else "initial_build", payload.price_overrides)
                sync_days(db, account, market, automatic=False, start=day)
        return plan


def sync(settings, *, default_suite_only=False):
    result = dict(portfolios_synced=0, fills_written=0, nav_days_written=0, skipped={}, market_http_requests=0)
    # A deployment hook on an unused workbench never creates storage.
    if not paper_path(settings).is_file():
        return result
    market = load_market(settings)
    with connection(settings, write=True) as db:
        condition = " AND is_default_suite=1" if default_suite_only else ""
        for account in rows(db, "SELECT * FROM paper_portfolios WHERE status='active'" + condition + " ORDER BY id"):
            uid = account["id"]
            if market.view is None and not market.bars:
                result["skipped"][uid] = "缺少本地盯市行情"
                continue
            start = next((d for d in market.days if d > (account["last_synced_day"] or "")), None)
            model = market.model(account["model_key"])
            reconcile_official(db, account, model)
            automatic = account["auto_rebalance"] and not model.reason and bool(model.latest)
            if account["auto_rebalance"] and not automatic:
                result["skipped"][uid] = model.reason or "缺少模型信号"
            if automatic:
                last_trade, = db.execute("SELECT MAX(trade_day) FROM paper_fills WHERE portfolio_id=?", (uid,)).fetchone()
                done = {r[0] for r in db.execute("SELECT signal_day FROM paper_rebalances WHERE portfolio_id=?", (uid,))}
                ready = set(market.days)
                for signal in model.signals:
                    day = market.opening_day(signal)
                    if (signal.day >= account["start_day"] and signal.day not in done and day in ready
                            and (not last_trade or day >= last_trade)):
                        start = min(start, day) if start else day
                        break
            if not start:
                continue
            fills, marked, waiting = sync_days(db, account, market, automatic=automatic,
                                               start=max(start, account["start_day"]))
            result["fills_written"] += fills
            result["nav_days_written"] += marked
            result["portfolios_synced"] += bool(marked)
            if waiting:
                result["skipped"][uid] = "等待标的开盘行情入账"
    return result


def fills(settings, uid, *, offset, limit, export):
    with connection(settings) as db:
        account_row(db, uid)
        sql = "SELECT * FROM paper_fills WHERE portfolio_id=? ORDER BY trade_day DESC,rowid DESC"
        if export:
            return rows(db, sql, (uid,))
        total, = db.execute("SELECT COUNT(*) FROM paper_fills WHERE portfolio_id=?", (uid,)).fetchone()
        return dict(items=rows(db, sql + " LIMIT ? OFFSET ?", (uid, limit, offset)), total=total,
                    offset=offset, limit=limit, has_more=offset + limit < total)


def ledger_positions(db, account, market, model, curve):
    day = account["last_synced_day"] or account["start_day"]
    nav = curve[-1]["nav_cents"] if curve else account["cash_cents"]
    assets = {"股票": 0., "宽基 ETF": 0., "黄金": 0., "纳指": 0., "国债": 0., "现金": 100 * account["cash_cents"] / nav if nav else 0}
    industries, result = {}, []
    current_targets = {target.code for target in model.latest.targets} if model.latest else set()
    for p in positions(db, account["id"]).values():
        code = p["code"]
        etf = p["asset_class"] == "etf"
        mark, mark_day = market.close(day, code)
        value = notional(mark, p["shares"], etf) if mark else 0
        weight = 100 * value / nav if nav else 0
        industry = market.industry(day, code) if not etf else ""
        category = {observer.GOLD: "黄金", QDII: "纳指", observer.BOND: "国债"}.get(code, "宽基 ETF") if etf else "股票"
        assets[category] += weight
        if not etf:
            industries[industry] = industries.get(industry, 0) + weight
        result.append(p | dict(last_price_rmb=mark / (1000 if etf else 100) if mark else None,
                               mark_day=mark_day, market_value_cents=value, weight_pct=weight,
                               in_model_target=code in current_targets, industry=industry))
    return result, assets, industries


def analytics(settings, uid):
    market = load_market(settings)
    with connection(settings) as db:
        account = account_row(db, uid)
        curve = curve_rows(db, uid)
        trades = fill_rows(db, uid)
        model = market.model(account["model_key"])
        current, assets, industries = ledger_positions(db, account, market, model, curve)
        fifo_stats, pnl = fifo(trades, current, market.days)
        for p in current:
            cost = pnl[p["code"]]["open_cost_cents"]
            p["avg_cost_rmb"] = cost / p["shares"] / 100
            p["unrealized_pnl_cents"] = pnl[p["code"]]["unrealized_pnl_cents"]
        ranking = sorted(pnl.values(), key=lambda p: (p["total_pnl_cents"], p["code"]))
        return dict(portfolio=portfolio_view(db, account, market, curve), curve=curve,
                    metrics=performance(curve, account["initial_cash_cents"], trades),
                    positions=current, assets=assets, industries=industries, fifo=fifo_stats,
                    monthly=monthly_returns(curve, account["initial_cash_cents"]),
                    top=list(reversed(ranking[-5:])), bottom=ranking[:5],
                    tracking=tracking(market, model, account, curve, trades))


def compare(settings, ids, align):
    market = load_market(settings)
    with connection(settings) as db:
        accounts = [account_row(db, uid) for uid in ids]
        curves = [curve_rows(db, uid) for uid in ids]
        intersection = set.intersection(*({p["day"] for p in curve} for curve in curves))
        common_start, common_end = (min(intersection), max(intersection)) if intersection else (None, None)
        items = []
        for account, original in zip(accounts, curves, strict=True):
            curve = [p for p in original if p["day"] in intersection] if align == "common" else original
            capital = curve[0]["nav_cents"] if align == "common" and curve else account["initial_cash_cents"]
            trades = [f for f in fill_rows(db, account["id"]) if curve and
                      (f["trade_day"] > curve[0]["day"] if align == "common" else f["trade_day"] >= curve[0]["day"])
                      and f["trade_day"] <= curve[-1]["day"]]
            if curve and align == "common":
                curve[0] = curve[0] | {"turnover_cents": 0}
            peak = capital
            benchmark = next((p["benchmark_nav_norm"] for p in curve if p["benchmark_nav_norm"]), None)
            points = []
            for p in curve:
                peak = max(peak, p["nav_cents"])
                points.append(dict(day=p["day"], nav_norm=p["nav_cents"] / capital,
                                   benchmark_nav_norm=p["benchmark_nav_norm"] / benchmark
                                   if benchmark and p["benchmark_nav_norm"] else None,
                                   drawdown_pct=100 * (p["nav_cents"] / peak - 1)))
            overlap = [p for p in curve if p["official_model_nav_norm"]]
            gap = None
            if len(overlap) >= 2:
                first, last = overlap[0], overlap[-1]
                gap = 1e4 * (last["nav_cents"] / first["nav_cents"] -
                             last["official_model_nav_norm"] / first["official_model_nav_norm"])
            items.append(dict(portfolio=portfolio_view(db, account, market, original),
                              curve=points, metrics=performance(curve, capital, trades), official_gap_bp=gap))
    return dict(align=align, common_start_day=common_start, common_end_day=common_end, items=items)
