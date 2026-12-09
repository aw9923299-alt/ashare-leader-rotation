"""Paper account transactions. This service only writes its own WAL database."""

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import logging
import os
import sqlite3
from uuid import uuid4

from fastapi import HTTPException

from research.v2 import phase15_three_pillar_observer as observer
from research.v2.frictions import Position, SLIP_TICK, affordable, clip_order, execution_price, fees, notional
from research.v2.three_pillar_v3_stress import stress_price

from ..db import read_snapshot, rows
from ..phase26_schemas import PaperCreate
from .paper_analytics import fee_total, fifo, fifo_lots, monthly_returns, performance, tracking
from .paper_market import CATALOG, distribution_terms, load_market
from .wallet_service import isolated_sqlite_path


DEFAULT_COMPARISON_MODELS = ("THREE_PILLAR_V3", "THREE_PILLAR_60_40", "E4M", "DEF50", "MACRO_GNB_SHARPE_INVVOL", "C3")
logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_portfolios (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, model_key TEXT NOT NULL,
    benchmark_key TEXT NOT NULL DEFAULT 'CSI300_Index',
    initial_cash_cents INTEGER NOT NULL CHECK(initial_cash_cents > 0),
    cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0), start_day TEXT NOT NULL, last_synced_day TEXT,
    auto_rebalance INTEGER NOT NULL DEFAULT 0 CHECK(auto_rebalance IN (0,1)),
    auto_rebalance_since TEXT,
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
    reason TEXT NOT NULL CHECK(reason IN ('initial_build','model_signal','auto_sync','manual_override','delist_settlement')),
    created_at TEXT NOT NULL, reference_price_ticks INTEGER NOT NULL, standard_slippage_cents INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS paper_fills_portfolio_day ON paper_fills(portfolio_id, trade_day);
CREATE TABLE IF NOT EXISTS paper_nav_daily (
    portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE, day TEXT NOT NULL,
    nav_cents INTEGER, cash_cents INTEGER NOT NULL, holdings_value_cents INTEGER,
    daily_return REAL, benchmark_nav_norm REAL, official_model_nav_norm REAL,
    turnover_cents INTEGER NOT NULL, holding_count INTEGER NOT NULL, weak_bond_active INTEGER NOT NULL DEFAULT 0,
    is_provisional INTEGER NOT NULL DEFAULT 0 CHECK(is_provisional IN (0,1)),
    valuation_status TEXT NOT NULL DEFAULT 'cash' CHECK(valuation_status IN ('cash','priced','stale','unpriceable')),
    valuation_reason TEXT,
    PRIMARY KEY(portfolio_id,day)
);
CREATE TABLE IF NOT EXISTS paper_rebalances (
    portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE,
    signal_day TEXT NOT NULL, trade_day TEXT NOT NULL, weak_bond_active INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed' CHECK(status IN ('pending_retry','partial','completed')),
    retry_codes TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(portfolio_id,signal_day)
);
CREATE TABLE IF NOT EXISTS paper_corporate_actions (
    portfolio_id TEXT NOT NULL REFERENCES paper_portfolios ON DELETE CASCADE,
    day TEXT NOT NULL, code TEXT NOT NULL, event_key TEXT NOT NULL, action_type TEXT NOT NULL,
    shares_delta INTEGER NOT NULL, cash_delta_cents INTEGER NOT NULL, tax_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL, unlock_day TEXT,
    PRIMARY KEY(portfolio_id,day,code,event_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS paper_default_suite_active ON paper_portfolios(model_key)
    WHERE is_default_suite=1 AND status='active';
"""
CSV_COLUMNS = ("id", "portfolio_id", "trade_day", "signal_day", "code", "name", "asset_class", "side", "shares",
               "price_ticks", "reference_price_ticks", "gross_cents", "commission_cents", "stamp_cents",
               "transfer_fee_cents", "slippage_cents", "reason", "created_at")
BLOCKERS = {"missing_quote": "当日开盘行情尚未入账", "suspended": "开盘停牌",
            "limit_up": "开盘涨停，无法买入", "limit_down": "开盘跌停，无法卖出",
            "below_lot": "目标差额不足一手", "insufficient_cash": "可用资金不足以完成目标订单（含费用）",
            "liquidity_cap": "订单触及前五日均成交额 1% 的上限",
            "not_constituent": "该股票在执行日已不属于策略成分池，不能买入",
            "membership_unknown": "缺少该股票执行日的成分资格证据，暂不能买入",
            "t1_locked": "T+1 交收限制，当日买入或未上市送转股暂不可卖出"}
RETRYABLE_BLOCKERS = {"limit_up", "limit_down", "suspended", "liquidity_cap", "insufficient_cash", "t1_locked",
                      "membership_unknown"}
SCHEMA_VERSION = 2
QDII = observer.NASDAQ


def paper_path(settings):
    root = settings.shadow_dir
    return isolated_sqlite_path(
        root, "paper", "paper_portfolios.sqlite3",
        (settings.database, root / "shadow_v7a.sqlite3", root / observer.FOLDER / observer.DB_NAME,
         root / "wallet/wallet_user.sqlite3"),
    )


def table_columns(db, table):
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def migrate(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version not in (0, 1):
        raise sqlite3.OperationalError("Unsupported paper database schema version")
    old_nav = table_columns(db, "paper_nav_daily")
    rebuild_nav = bool(old_nav and "valuation_status" not in old_nav)
    additions = {
        "paper_portfolios": {"is_default_suite": "INTEGER NOT NULL DEFAULT 0 CHECK(is_default_suite IN (0,1))",
                             "auto_rebalance_since": "TEXT"},
        "paper_nav_daily": {"is_provisional": "INTEGER NOT NULL DEFAULT 0 CHECK(is_provisional IN (0,1))"},
        "paper_rebalances": {"status": "TEXT NOT NULL DEFAULT 'completed' CHECK(status IN ('pending_retry','partial','completed'))",
                             "retry_codes": "TEXT NOT NULL DEFAULT '[]'"},
    }
    for table, columns in additions.items():
        existing = table_columns(db, table)
        for name, spec in columns.items():
            if existing and name not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
    old_fills = db.execute("SELECT sql FROM sqlite_schema WHERE name='paper_fills'").fetchone()
    rebuild = bool(old_fills and "'delist_settlement'" not in old_fills[0])
    if rebuild:
        db.execute("ALTER TABLE paper_fills RENAME TO paper_fills_legacy")
        db.execute("DROP INDEX IF EXISTS paper_fills_portfolio_day")
    if rebuild_nav:
        db.execute("ALTER TABLE paper_nav_daily RENAME TO paper_nav_legacy")
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    if rebuild:
        fields = ",".join((*CSV_COLUMNS, "standard_slippage_cents"))
        db.execute(f"INSERT INTO paper_fills ({fields}) SELECT {fields} FROM paper_fills_legacy ORDER BY rowid")
        db.execute("DROP TABLE paper_fills_legacy")
    if rebuild_nav:
        # Older provisional totals could silently omit one or all holdings.
        # Preserve exact marks and cash; provisional totals need their holdings priced again.
        uncertain = "holding_count>0" if "is_provisional" not in old_nav else (
            "holding_count>0 AND (is_provisional=1 OR holdings_value_cents<=0)")
        db.execute(f"""INSERT INTO paper_nav_daily
            (portfolio_id,day,nav_cents,cash_cents,holdings_value_cents,daily_return,
             benchmark_nav_norm,official_model_nav_norm,turnover_cents,holding_count,
             weak_bond_active,is_provisional,valuation_status,valuation_reason)
            SELECT portfolio_id,day,CASE WHEN NOT ({uncertain}) THEN nav_cents END,cash_cents,
                   CASE WHEN NOT ({uncertain}) THEN holdings_value_cents END,
                   CASE WHEN NOT ({uncertain}) AND
                        NOT LAG(({uncertain}),1,0) OVER (PARTITION BY portfolio_id ORDER BY day) THEN daily_return END,
                   benchmark_nav_norm,official_model_nav_norm,turnover_cents,holding_count,weak_bond_active,
                   ({uncertain}),CASE WHEN {uncertain} THEN 'unpriceable' WHEN holding_count=0 THEN 'cash' ELSE 'priced' END,
                   CASE WHEN {uncertain} THEN '旧账本缺少逐项估值证据' END
            FROM paper_nav_legacy""")
        db.execute("DROP TABLE paper_nav_legacy")
    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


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
    timeout_ms = min(120_000, max(1_000, int(os.environ.get("PHASE7A_SQLITE_TIMEOUT_MS", "30000"))))
    with closing(sqlite3.connect(path.as_uri() + "?mode=rwc", uri=True, timeout=timeout_ms / 1000)) as db:
        db.row_factory = sqlite3.Row
        journal, = db.execute("PRAGMA journal_mode").fetchone()
        if journal != "wal" and db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("Paper WAL unavailable")
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            migrate(db)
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


def curve_rows(db, uid, market=None):
    curve = rows(db, "SELECT * FROM paper_nav_daily WHERE portfolio_id=? ORDER BY day", (uid,))
    if not curve:
        held = positions(db, uid) if market is not None else {}
        if held:
            # An imported position snapshot may predate the first stored NAV.
            account = account_row(db, uid)
            day = max(p["updated_day"] for p in held.values())
            value, status, reason = marked_value(market, day, held)
            nav = account["cash_cents"] + value if value is not None else None
            return [dict(day=day, nav_cents=nav, cash_cents=account["cash_cents"], holdings_value_cents=value,
                         daily_return=None, benchmark_nav_norm=None, official_model_nav_norm=None, turnover_cents=0,
                         holding_count=len(held), weak_bond_active=observer.BOND in held,
                         is_provisional=status in ("stale", "unpriceable"), valuation_status=status, valuation_reason=reason)]
        return curve
    if "valuation_status" in curve[0]:
        return curve
    # A read-only request must also recognize pre-migration provisional subtotals.
    previous_unknown = False
    for row in curve:
        unknown = bool(row["holding_count"] and (row.get("is_provisional", True) or not row["holdings_value_cents"]))
        row.update(is_provisional=unknown, valuation_status="unpriceable" if unknown else
                   "priced" if row["holding_count"] else "cash",
                   valuation_reason="旧账本缺少逐项估值证据" if unknown else None)
        if unknown:
            row.update(nav_cents=None, holdings_value_cents=None)
        if previous_unknown or unknown:
            row["daily_return"] = None
        previous_unknown = unknown
    if market is not None and any(p["is_provisional"] for p in curve):
        revalue_rows(db, account_row(db, uid), market, curve)
    return curve


def fill_rows(db, uid):
    return rows(db, "SELECT * FROM paper_fills WHERE portfolio_id=? ORDER BY trade_day,rowid", (uid,))


def action_rows(db, uid):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='paper_corporate_actions'").fetchone():
        return []
    return rows(db, "SELECT * FROM paper_corporate_actions WHERE portfolio_id=? ORDER BY day,rowid", (uid,))


def rebalance_row(db, uid, signal_day):
    row = db.execute("SELECT * FROM paper_rebalances WHERE portfolio_id=? AND signal_day=?", (uid, signal_day)).fetchone()
    return {"status": "completed", "retry_codes": "[]"} | dict(row) if row else None


def latest_execution_day(db, uid):
    return db.execute("""SELECT MAX(trade_day) FROM (
                         SELECT trade_day FROM paper_fills WHERE portfolio_id=?
                         UNION ALL SELECT trade_day FROM paper_rebalances WHERE portfolio_id=?)""", (uid, uid)).fetchone()[0]


def save_position(db, uid, code, held, day):
    if code not in held:
        db.execute("DELETE FROM paper_positions WHERE portfolio_id=? AND code=?", (uid, code))
        return
    row = held[code]
    db.execute("""INSERT OR REPLACE INTO paper_positions
               (portfolio_id,code,name,asset_class,shares,avg_cost_cents,updated_day) VALUES(?,?,?,?,?,?,?)""",
               (uid, code, row["name"], row["asset_class"], row["shares"], row["avg_cost_cents"], day))


def save_fill(db, uid, day, signal_day, leg, reason):
    entry = leg | dict(id=str(uuid4()), portfolio_id=uid, signal_day=signal_day, trade_day=day,
                       created_at=now(), reason=reason)
    fields = (*CSV_COLUMNS, "standard_slippage_cents")
    db.execute(f"INSERT INTO paper_fills ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
               tuple(entry[key] for key in fields))


def rounded_cents(amount):
    return int(amount.to_integral_value(ROUND_HALF_UP))


def dividend_tax(lots, day, per_share):
    """Simulate ex-date withholding at the shared FIFO rates of 20%, 10%, or 0%.

    Holding periods are measured in calendar days (up to 30, up to 365, or longer).
    """
    position = Position(taxable=True)
    for lot in lots:
        position.buy(date.fromisoformat(lot.bought).toordinal(), lot.shares)
    ordinal = date.fromisoformat(day).toordinal()
    payment = position.register(float(per_share), ordinal)
    payment.paid = True
    return position.sell(ordinal, position.shares)


def corporate_changes(account, market, day, held, ledger):
    """Project pre-open events on the supplied book, without writing SQLite."""
    uid = account["id"]
    relevant = {code: [e for e in market.events.get(code, ()) if e["day"] == day]
                for code in held}
    delists = {code: market.delisted[code] for code in held if market.delisted.get(code, "9999") <= day}
    if not delists and not any(relevant.values()):
        return [], []
    history, trades = ledger()
    applied = {(a["day"], a["code"], a["event_key"]) for a in history}
    # Recover the previous close's position even when revisiting a session
    # whose opening trades or share credits are already in the ledger.
    position_changes = Counter()
    for fill in trades:
        if fill["trade_day"] >= day:
            direction = 1 if fill["side"] == "BUY" else -1
            position_changes[fill["code"]] += direction * fill["shares"]
    for action in history:
        if action["day"] >= day and action["action_type"] in {"bonus", "split"}:
            position_changes[action["code"]] += action["shares_delta"]
    overnight_lots = fifo_lots([f for f in trades if f["trade_day"] < day],
                              [a for a in history if a["day"] < day])
    actions, settlements = [], []

    def record(code, key, kind, shares=0, cash=0, tax=0, unlock=None):
        applied.add((day, code, key))
        actions.append(dict(portfolio_id=uid, day=day, code=code, event_key=key, action_type=kind, shares_delta=shares,
                            cash_delta_cents=cash, tax_cents=tax, created_at=now(), unlock_day=unlock))
        account["cash_cents"] += cash

    for code, events in relevant.items():
        if not events:
            continue
        position = held[code]
        etf = position["asset_class"] == "etf"
        overnight = position["shares"] - position_changes[code]
        if overnight <= 0:
            continue
        lots = overnight_lots[code]
        fifo_matches = sum(lot.shares for lot in lots) == overnight
        cost = sum(lot.cost for lot in lots) if fifo_matches else position["avg_cost_cents"] * position["shares"]
        # Every distribution on this ex date uses the same previous-close shares.
        for event in events:
            per_share, factor = distribution_terms(event, etf)
            identity = event.get("id") or sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
            if per_share > 0 and (day, code, f"{identity}:cash") not in applied:
                gross = rounded_cents(overnight * per_share * 100)
                # Paper cash is available at the ex-date open, including when
                # the announced pay date is later. The ledger records net cash
                # and tax separately. ETFs and snapshots without matching FIFO
                # history receive the gross amount under this simulation policy.
                tax = dividend_tax(lots, day, per_share) if not etf and fifo_matches else 0
                record(code, f"{identity}:cash", "dividend", cash=gross - tax, tax=tax)
            if factor == 1 or (day, code, f"{identity}:shares") in applied:
                continue
            delta = rounded_cents(overnight * factor) - overnight if etf else int(overnight * (factor - 1))
            adjusted = position["shares"] + delta
            unlock = event.get("div_listdate") or event.get("share_date")
            record(code, f"{identity}:shares", "split" if etf else "bonus", shares=delta,
                   unlock=unlock if not etf and unlock and unlock > day else None)
            if not adjusted:
                del held[code]
                break
            # The FIFO lots retain the exact total cost. This column is the rounded per-share display.
            position.update(shares=adjusted, avg_cost_cents=rounded_cents(Decimal(cost) / adjusted), updated_day=day)
    for code, delist in delists.items():
        if code not in held:
            continue
        price = market.settlement_price(delist, code)
        if price is None:
            raise HTTPException(409, f"{code} 缺少退市前最后有效收盘价")
        position = held.pop(code)
        shares = position["shares"]
        gross = notional(price, shares, position["asset_class"] == "etf")
        record(code, f"delist:{delist}", "delist", shares=-shares, cash=gross)
        settlements.append(dict(code=code, name=position["name"], asset_class=position["asset_class"], side="SELL",
                                shares=shares, price_ticks=price, reference_price_ticks=price, gross_cents=gross,
                                commission_cents=0, stamp_cents=0, transfer_fee_cents=0, slippage_cents=0,
                                standard_slippage_cents=0))
    return actions, settlements


def project_corporate_actions(db, account, market, day, held, staged=()):
    uid = account["id"]
    return corporate_changes(account, market, day, held, lambda: (action_rows(db, uid) + list(staged), fill_rows(db, uid)))


def apply_corporate_actions(db, account, market, day, held):
    actions, settlements = project_corporate_actions(db, account, market, day, held)
    for action in actions:
        db.execute("""INSERT INTO paper_corporate_actions
                   (portfolio_id,day,code,event_key,action_type,shares_delta,cash_delta_cents,tax_cents,created_at,unlock_day)
                   VALUES (:portfolio_id,:day,:code,:event_key,:action_type,:shares_delta,:cash_delta_cents,
                           :tax_cents,:created_at,:unlock_day)""", action)
    for code in {action["code"] for action in actions if action["shares_delta"]}:
        save_position(db, account["id"], code, held, day)
    for leg in settlements:
        save_fill(db, account["id"], day, day, leg, "delist_settlement")
    if actions:
        db.execute("UPDATE paper_portfolios SET cash_cents=? WHERE id=?", (account["cash_cents"], account["id"]))
    return len(settlements)


def sale_locks(db, uid, day, staged):
    locked = Counter(dict(db.execute("""SELECT code,SUM(shares) FROM paper_fills WHERE portfolio_id=? AND trade_day=?
                                     AND side='BUY' AND asset_class='stock' GROUP BY code""", (uid, day))))
    for action in (*action_rows(db, uid), *staged):
        if action["unlock_day"] and action["day"] <= day < action["unlock_day"]:
            locked[action["code"]] += action["shares_delta"]
    return locked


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
    curve = curve if curve is not None else curve_rows(db, uid, market)
    model = market.model(account["model_key"])
    latest = model.latest
    applied = rebalance_row(db, uid, latest.day) if latest else None
    held = positions(db, uid)
    capital, _, note = model.reference(account["initial_cash_cents"])
    metrics = performance(curve, account["initial_cash_cents"])
    return account | dict(nav_cents=curve[-1]["nav_cents"] if curve else account["cash_cents"],
                          valuation_status=curve[-1]["valuation_status"] if curve else "cash",
                          valuation_reason=curve[-1]["valuation_reason"] if curve else None,
                          is_default_suite=bool(account.get("is_default_suite", 0)),
                          total_return_pct=metrics["total_return_pct"], max_drawdown_pct=metrics["max_drawdown_pct"],
                          auto_rebalance_since=account.get("auto_rebalance_since"),
                          official_reference_capital_rmb=capital, official_reference_note=note,
                          pending_rebalance=bool(account["status"] == "active" and latest and
                                                 (not applied or applied["status"] != "completed")),
                          qdii_premium_notice=notice(held.keys() |
                                                     ({t.code for t in latest.targets} if latest else set())),
                          weak_bond_active=observer.BOND in held)


def portfolios(settings, status):
    with connection(settings) as db:
        if db is None:
            return []
        sql = "SELECT * FROM paper_portfolios"
        args = ()
        if status != "all":
            sql += " WHERE status=?"
            args = (status,)
        accounts = rows(db, sql + " ORDER BY created_at,id", args)
        if not accounts:
            return []
        market = load_market(settings)
        return [portfolio_view(db, row, market) for row in accounts]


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


def order_capacity(shares, price, cap, *, etf, fractional=False):
    if fractional:
        # Apply the same cents limit while retaining the fractional comparator's share precision.
        filled = shares if cap is None else min(shares, cap * (10 if etf else 1) / price)
        return filled, filled < shares
    return clip_order(shares, price, cap, etf=etf)


def opening_mark(market, day, prior, code, *, etf=False):
    bar = market.bar(day, code)
    if bar and bar.opening:
        return bar.opening
    price, quoted = market.raw_close(prior, code) if prior < day else (None, None)
    return market.adjust_mark(code, price, quoted, day, etf=etf) or 0


def scoped_codes(signal, held):
    targets = {t.code: t.asset_class for t in signal.targets}
    assets = {code: p["asset_class"] for code, p in held.items()} | targets
    scope = signal.rebalance_scope
    if scope is None:
        return set(assets)
    return {code for code, asset in assets.items()
            if (asset == "stock" and "defense" in scope)
            or (asset == "etf" and code in observer.MACRO_CODES and "macro" in scope)
            or (asset == "etf" and "attack" in scope and (code not in observer.MACRO_CODES or code in signal.attack_codes))}


def starting_signal(market, model, start):
    signal = next((s for s in reversed(model.signals) if (market.opening_day(s) or "9999") <= start), None)
    return replace(signal, rebalance_scope=None) if signal else None


def plan_orders(market, day, signal, held, cash, mode, overrides, today_bought=None, only_codes=None, *,
                min_trade_cents=0, min_drift_pct=0, traded_cents=None, constituent_required=False):
    prior = max((d for d in market.days if d < day), default=signal.day)
    targets = {t.code: t for t in signal.targets if t.weight > 0 and market.delisted.get(t.code, "9999") > day}
    allowed = scoped_codes(signal, held) if only_codes is None else only_codes
    union = sorted((held.keys() | targets.keys()) & allowed)
    today_bought = today_bought or {}
    traded_cents = traded_cents or {}
    assets = {code: p["asset_class"] for code, p in held.items()} | {code: t.asset_class for code, t in targets.items()}
    marks = {code: opening_mark(market, day, prior, code, etf=assets[code] == "etf") for code in assets}
    nav = cash + sum(notional(marks[code], p["shares"], p["asset_class"] == "etf") for code, p in held.items())
    orders, legs, blockers = [], [], []
    skipped, required = [], set()
    ineligible_buys = set()
    opening_cash = cash

    def block(code, side, reason, detail=None):
        blockers.append(dict(code=code, side=side, reason=reason, detail=detail or BLOCKERS[reason]))

    for code in union:
        current, target = held.get(code), targets.get(code)
        etf = (target.asset_class if target else current["asset_class"]) == "etf"
        n = current["shares"] if current else 0
        mark = marks[code]
        bar = market.bar(day, code)
        if target and not mark:
            reason = market.buy_blocker(day, code, constituent_required=constituent_required, etf=etf) if not n else None
            if reason:
                ineligible_buys.add(code)
            block(code, "BUY", reason or ("suspended" if bar else "missing_quote"))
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
            if delta > 0 and (reason := market.buy_blocker(day, code, constituent_required=constituent_required, etf=etf)):
                ineligible_buys.add(code)
                block(code, side, reason)
                continue
            # Only full exits can include an odd lot.
            quantity = abs(delta) if not want else abs(delta) // 100 * 100
            t1_locked = False
            if side == "SELL" and not etf:
                unlocked = max(0, n - today_bought.get(code, 0))
                t1_locked = abs(delta) > unlocked
                if t1_locked:
                    quantity = min(quantity, unlocked if not want else unlocked // 100 * 100)
                    if not quantity:
                        block(code, side, "t1_locked")
                        continue
            if not n or not want:
                required.add(code)
            elif quantity and code not in overrides and (min_trade_cents or min_drift_pct):
                est_gross = notional(mark, quantity, etf)
                drift = abs(Decimal(notional(mark, n, etf)) / nav - Decimal(str(target.weight))) * 100
                if ((min_trade_cents and est_gross < min_trade_cents)
                        or (min_drift_pct and drift < min_drift_pct)):
                    skipped.append((code, side, quantity, est_gross, drift))
                    continue
            if t1_locked:
                block(code, side, "t1_locked")
            name = target.name if target else current["name"]
            if quantity:
                orders.append((side, code, name, etf, quantity, bar, amount))
            else:
                block(code, side, "below_lot")

    planned_codes = {code for _, code, *_ in orders}
    if set(overrides) - planned_codes - ineligible_buys:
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
        cap = market.adv_cap(day, code)
        remaining = None if cap is None else max(0, cap - traded_cents.get(code, 0))
        if remaining is not None and remaining < notional(price, 100, etf):
            quantity, clipped = 0, True
        else:
            quantity, clipped = order_capacity(quantity, price, remaining, etf=etf)
        if clipped:
            block(code, side, "liquidity_cap", f"{BLOCKERS['liquidity_cap']}，下单前当日剩余额度 {remaining} 分")
        if not sell:
            funded = affordable(price, cash, quantity, day, etf=etf, transfer=True)
            if funded < quantity:
                block(code, side, "insufficient_cash")
            quantity = funded
        if not quantity:
            continue
        gross = notional(price, quantity, etf)
        commission, stamp, transfer = fees(gross, day, sell=sell, etf=etf, transfer=True)
        if sell and cash + gross < commission + stamp + transfer:
            block(code, side, "insufficient_cash")
            continue
        cash += (gross if sell else -gross) - commission - stamp - transfer
        opening_value = notional(opening, quantity, etf)
        direction = -1 if sell else 1
        legs.append(dict(code=code, name=name, asset_class=asset, side=side, shares=quantity, price_ticks=price,
                         reference_price_ticks=opening, gross_cents=gross, commission_cents=commission,
                         stamp_cents=stamp, transfer_fee_cents=transfer, slippage_cents=direction * (gross - opening_value),
                         standard_slippage_cents=direction * (notional(standard, quantity, etf) - opening_value)))
    assert cash >= 0
    if required and any(side == "SELL" for _, side, *_ in skipped):
        # A skipped sale can remove cash that would fund a new position. Preserve
        # the original executable legs if either mandatory side would fill less.
        original = plan_orders(market, day, signal, held, opening_cash, mode, overrides, today_bought, only_codes,
                               traded_cents=traded_cents, constituent_required=constituent_required)
        filled = {leg["code"]: leg["shares"] for leg in legs}
        if any(leg["code"] in required and filled.get(leg["code"], 0) < leg["shares"]
               for leg in original["diff_legs"]):
            logger.info("paper_rebalance_deadband_bypassed day=%s signal_day=%s reason=required_fill_funding",
                        day, signal.day)
            return original
    for code, side, quantity, gross, drift in skipped:
        logger.info("paper_rebalance_deadband_skip day=%s signal_day=%s code=%s side=%s shares=%d "
                    "estimated_gross_cents=%d drift_pct=%s", day, signal.day, code, side, quantity, gross, drift)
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
        save_fill(db, uid, day, plan["signal_day"], leg, "manual_override" if leg["code"] in overrides else reason)
    for code in {leg["code"] for leg in legs}:
        save_position(db, uid, code, held, day)
    save_rebalance_status(db, uid, plan)
    account["cash_cents"] = plan["estimated_cash_after_cents"]
    account["updated_at"] = now()
    db.execute("UPDATE paper_portfolios SET cash_cents=?,updated_at=? WHERE id=?",
               (account["cash_cents"], account["updated_at"], uid))


def save_rebalance_status(db, uid, plan):
    retry = sorted({b["code"] for b in plan["blockers"] if b["reason"] in RETRYABLE_BLOCKERS | {"missing_quote"}})
    prior = rebalance_row(db, uid, plan["signal_day"])
    partially_filled = plan["diff_legs"] or (prior and prior["status"] == "partial")
    state = ("partial" if partially_filled else "pending_retry") if retry else "completed"
    db.execute("""UPDATE paper_rebalances SET status='completed',retry_codes='[]'
                  WHERE portfolio_id=? AND signal_day<? AND status!='completed'""", (uid, plan["signal_day"]))
    db.execute("""INSERT INTO paper_rebalances (portfolio_id,signal_day,trade_day,weak_bond_active,status,retry_codes)
                  VALUES(?,?,?,?,?,?) ON CONFLICT(portfolio_id,signal_day) DO UPDATE SET
                  trade_day=excluded.trade_day,weak_bond_active=excluded.weak_bond_active,
                  status=excluded.status,retry_codes=excluded.retry_codes""",
               (uid, plan["signal_day"], plan["trade_day"], plan["weak_bond_active"], state, json.dumps(retry)))


def check_model(market, key):
    model = market.model(key)
    if reason := unavailable_reason(model):
        raise HTTPException(409, reason)
    if not market.days:
        raise HTTPException(409, "暂无已入账交易日")
    return model


def build_plan(db, account, market, payload, *, settings, signal=None, day=None, prepared=False):
    if account["status"] != "active":
        raise HTTPException(409, "请先恢复此模拟仓位")
    model = check_model(market, account["model_key"])
    uid = account["id"]
    if payload is not None and payload.trade_day:
        day = payload.trade_day.isoformat()
        signal = next((s for s in reversed(model.signals) if (market.opening_day(s) or "9999") <= day), None)
    else:
        day = day or market.days[-1]
        signal = signal or model.latest
    if day not in market.days or day < account["start_day"]:
        raise HTTPException(422, "成交日须在建仓日至最新已入账交易日之间")
    if signal is None:
        raise HTTPException(409, "成交日前没有可用模型信号")
    last_trade = latest_execution_day(db, uid)
    if last_trade and day < last_trade:
        raise HTTPException(409, "成交日早于上一笔成交或调仓确认日")
    if any(action["day"] > day for action in action_rows(db, uid)):
        raise HTTPException(409, "成交日早于已入账的公司行为")
    if (market.opening_day(signal) or "9999") > day and payload is not None:
        pending = next((s for s in reversed(model.signals) if s.day < signal.day
                        and (market.opening_day(s) or "9999") <= day
                        and (r := rebalance_row(db, uid, s.day)) and r["status"] != "completed"), None)
        if pending:
            signal = pending
    opening = market.opening_day(signal)
    held = positions(db, uid)
    result = dict(portfolio_id=uid, signal_day=signal.day, trade_day=day, next_open_day=opening,
                  qdii_premium_notice=notice(held.keys() | {t.code for t in signal.targets}),
                  weak_bond_active=signal.weak_bond)
    prior = rebalance_row(db, uid, signal.day)
    if prior and prior["status"] == "completed":
        raise HTTPException(409, "该信号已经处理，请等待新信号")
    if opening is None or day < opening:
        return result | dict(trade_day=None, preview_token=None, waiting_reason="等待信号后的首个交易日开盘行情入账",
                             diff_legs=[], blockers=[], estimated_cash_after_cents=account["cash_cents"],
                             estimated_idle_cash_pct=0, total_fee_cents=0, total_slippage_cents=0)
    staged = []
    if not prepared:
        account = account.copy()
        start = min(day, account["last_synced_day"] or account["start_day"])
        for session in market.days:
            if start <= session <= day:
                actions, _ = project_corporate_actions(db, account, market, session, held, staged)
                staged.extend(actions)
    if not held and not last_trade:
        signal = replace(signal, rebalance_scope=None)
    overrides = payload.price_overrides if payload else {}
    retry_codes = set(json.loads(prior["retry_codes"])) if prior else None
    min_trade_cents = Decimal(str(settings.paper_rebalance_min_trade_rmb)) * 100
    min_drift_pct = Decimal(str(settings.paper_rebalance_min_drift_pct))
    if min_trade_cents or min_drift_pct:
        # Compare signal regimes, since the macro sleeve can also own the bond
        # ETF. Exclude this signal's row so retries retain the same exemption.
        previous_regime = db.execute("""
            SELECT weak_bond_active FROM paper_rebalances
            WHERE portfolio_id=? AND signal_day<? ORDER BY signal_day DESC LIMIT 1
        """, (uid, signal.day)).fetchone()
        if signal.weak_bond != bool(previous_regime and previous_regime[0]):
            min_trade_cents = min_drift_pct = 0
    traded_cents = dict(db.execute("""SELECT code,SUM(gross_cents) FROM paper_fills
                                      WHERE portfolio_id=? AND trade_day=? GROUP BY code""", (uid, day)))
    base = plan_orders(market, day, signal, held, account["cash_cents"], account["slippage_mode"], overrides,
                       sale_locks(db, uid, day, staged), retry_codes,
                       min_trade_cents=min_trade_cents, min_drift_pct=min_drift_pct, traded_cents=traded_cents,
                       constituent_required=model.constituent_required)
    token = sha256(json.dumps([uid, signal.day, day, account["updated_at"], sorted((p["code"], p["shares"]) for p in held.values()),
                               [(t.code, t.weight) for t in signal.targets], overrides, base], sort_keys=True).encode()).hexdigest()
    if payload and payload.preview_token and token != payload.preview_token:
        raise HTTPException(409, "信号、行情或仓位已更新，请重新生成预览")
    return result | base | dict(preview_token=token, waiting_reason=None)


def mark_day(db, account, market, model, day, held):
    uid = account["id"]
    values, status, reason = marked_value(market, day, held)
    nav = account["cash_cents"] + values if values is not None else None
    prev = db.execute("SELECT nav_cents FROM paper_nav_daily WHERE portfolio_id=? AND day<? ORDER BY day DESC LIMIT 1",
                      (uid, day)).fetchone()
    base = prev[0] if prev else account["initial_cash_cents"]
    turnover, = db.execute("SELECT COALESCE(SUM(gross_cents),0) FROM paper_fills WHERE portfolio_id=? AND trade_day=?",
                           (uid, day)).fetchone()
    benchmark_base = next((market.benchmark[d] for d in market.days if d >= account["start_day"] and d in market.benchmark), None)
    _, series, _ = model.reference(account["initial_cash_cents"])
    official_base = next((value for d, value in series.items() if d >= account["start_day"] and value > 0), None)
    benchmark = market.benchmark.get(day)
    official = series.get(day)
    db.execute("""INSERT OR REPLACE INTO paper_nav_daily
               (portfolio_id,day,nav_cents,cash_cents,holdings_value_cents,daily_return,benchmark_nav_norm,
                official_model_nav_norm,turnover_cents,holding_count,weak_bond_active,is_provisional,valuation_status,valuation_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (uid, day, nav, account["cash_cents"], values, nav / base - 1 if nav is not None and base else None,
                benchmark / benchmark_base if benchmark and benchmark_base else None,
                official / official_base if official and official_base else None, turnover, len(held),
                int(observer.BOND in held), status in ("stale", "unpriceable"), status, reason))
    if not account["last_synced_day"] or day > account["last_synced_day"]:
        account["last_synced_day"] = day
        db.execute("UPDATE paper_portfolios SET last_synced_day=? WHERE id=?", (day, uid))


def sync_days(db, account, market, *, settings, automatic, start, replay=False, end=None):
    model = market.model(account["model_key"])
    schedule = {}
    uid = account["id"]
    if automatic and not model.reason:
        since = account["start_day"] if replay else account["auto_rebalance_since"] or account["start_day"]
        for signal in model.signals:
            opening = market.opening_day(signal)
            if signal.day < since:
                continue
            if opening:
                schedule[max(start, opening)] = signal
        if replay and (initial := starting_signal(market, model, account["start_day"])):
            schedule[start] = initial
    filled = marked = 0
    waiting = False
    held = positions(db, uid)
    active = None
    for day in market.days:
        if day < start:
            continue
        if end and day >= end:
            break
        filled += apply_corporate_actions(db, account, market, day, held)
        active = schedule.get(day, active)
        if active:
            previous = rebalance_row(db, uid, active.day)
            if not previous or previous["status"] != "completed":
                plan = build_plan(db, account, market, None, settings=settings, signal=active, day=day, prepared=True)
                waiting = any(b["reason"] == "missing_quote" for b in plan["blockers"])
                if waiting and replay:
                    raise HTTPException(409, f"{day} 缺少模型所需开盘行情，回溯未落账")
                reason = "initial_build" if replay and not held else "model_signal" if replay else "auto_sync"
                save_plan(db, account, plan, reason, {})
                filled += len(plan["diff_legs"])
                held = positions(db, uid)
        mark_day(db, account, market, model, day, held)
        marked += 1
    return filled, marked, waiting


def reconcile_official(db, account, model):
    _, series, _ = model.reference(account["initial_cash_cents"])
    covered = {day: value for day, value in series.items() if day >= account["start_day"] and value > 0}
    base = next(iter(covered.values()), 1)
    updated = []
    for day, prior in db.execute("SELECT day,official_model_nav_norm FROM paper_nav_daily WHERE portfolio_id=?",
                                 (account["id"],)):
        value = covered[day] / base if day in covered else None
        if value != prior:
            updated.append((value, account["id"], day))
    db.executemany("UPDATE paper_nav_daily SET official_model_nav_norm=? WHERE portfolio_id=? AND day=?", updated)


def marked_value(market, day, held):
    total, missing, stale = 0, [], []
    for code, position in held.items():
        etf = position["asset_class"] == "etf"
        price, quoted = market.close(day, code, etf=etf)
        if price is None:
            missing.append(code)
        else:
            total += notional(price, position["shares"], etf)
            if quoted != day:
                stale.append(code)
    if missing:
        return None, "unpriceable", "缺少持仓报价：" + "、".join(sorted(missing))
    if stale:
        return total, "stale", "持仓沿用旧价：" + "、".join(sorted(stale))
    return total, "priced" if held else "cash", None


def revalue_rows(db, account, market, curve):
    """Reconstruct close holdings backwards from the persisted position snapshot."""
    uid = account["id"]
    held = positions(db, uid)
    assets = {code: p["asset_class"] for code, p in held.items()}
    changes = []
    for fill in fill_rows(db, uid):
        assets[fill["code"]] = fill["asset_class"]
        delta = fill["shares"] if fill["side"] == "BUY" else -fill["shares"]
        changes.append((fill["trade_day"], fill["code"], delta))
    changes.extend((a["day"], a["code"], a["shares_delta"]) for a in action_rows(db, uid)
                   if a["action_type"] in ("split", "bonus"))
    changes.sort()
    changed = set()
    for row in reversed(curve):
        day = row["day"]
        while changes and changes[-1][0] > day:
            _, code, delta = changes.pop()
            p = held.setdefault(code, {"shares": 0, "asset_class": assets.get(code)})
            p["shares"] -= delta
            if not p["shares"]:
                del held[code]
        if not row["is_provisional"]:
            continue
        if len(held) != row["holding_count"] or any(p["shares"] <= 0 or not p["asset_class"] for p in held.values()):
            value, status, reason = None, "unpriceable", "缺少完整的历史持仓数量证据"
        else:
            value, status, reason = marked_value(market, day, held)
        mark = dict(holdings_value_cents=value, nav_cents=row["cash_cents"] + value if value is not None else None,
                    valuation_status=status, valuation_reason=reason, is_provisional=status in ("stale", "unpriceable"))
        if any(row[k] != v for k, v in mark.items()):
            row.update(mark)
            changed.add(day)
    updates = []
    previous = account["initial_cash_cents"]
    for row in curve:
        nav = row["nav_cents"]
        daily = nav / previous - 1 if nav is not None and previous else None
        if daily != row["daily_return"] or row["day"] in changed:
            row["daily_return"] = daily
            updates.append(row)
        previous = nav
    return updates


def repair_provisional_marks(db, account, market):
    uid = account["id"]
    if not db.execute("SELECT 1 FROM paper_nav_daily WHERE portfolio_id=? AND is_provisional=1 LIMIT 1",
                      (uid,)).fetchone():
        return 0
    return db.executemany("""UPDATE paper_nav_daily SET nav_cents=:nav_cents,holdings_value_cents=:holdings_value_cents,
        daily_return=:daily_return,is_provisional=:is_provisional,valuation_status=:valuation_status,
        valuation_reason=:valuation_reason WHERE portfolio_id=:portfolio_id AND day=:day""",
        revalue_rows(db, account, market, curve_rows(db, uid))).rowcount


def portfolio_start(market, payload):
    model = check_model(market, payload.model_key)
    latest = market.days[-1]
    if payload.start_mode == "backfill":
        start = payload.start_day.isoformat() if payload.start_day else ""
        _, series, _ = model.reference(payload.initial_cash_cents)
        if start not in market.days or not model.signals[0].day <= start <= next(reversed(series), latest):
            raise HTTPException(422, "起跑日须为模型本地可用信号区间内的已入账交易日")
    else:
        if payload.start_day is not None:
            raise HTTPException(422, "前瞻建仓使用最新已入账交易日")
        start = latest
    if payload.execute_immediately and (not payload.auto_rebalance or payload.start_mode != "latest"):
        raise HTTPException(422, "立即建仓须选前瞻并启用自动调仓")
    return start


def insert_portfolio(db, market, payload, start, *, settings, is_default_suite=False):
    ts = now()
    account = dict(id=str(uuid4()), name=payload.name, model_key=payload.model_key, benchmark_key=payload.benchmark_key,
                   initial_cash_cents=payload.initial_cash_cents, cash_cents=payload.initial_cash_cents,
                   start_day=start, last_synced_day=None, auto_rebalance=int(payload.auto_rebalance),
                   auto_rebalance_since=start if payload.auto_rebalance else None,
                   slippage_mode=payload.slippage_mode, status="active", is_default_suite=int(is_default_suite),
                   notes=payload.notes, created_at=ts, updated_at=ts)
    replay = payload.start_mode == "backfill"
    keys = tuple(account)
    db.execute(f"INSERT INTO paper_portfolios ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
               tuple(account.values()))
    execution = None
    if payload.execute_immediately:
        execution = build_plan(db, account, market, None, settings=settings,
                               signal=starting_signal(market, market.model(account["model_key"]), start))
        if execution["trade_day"]:
            save_plan(db, account, execution, "initial_build", {})
    sync_days(db, account, market, settings=settings, automatic=replay, start=start, replay=replay)
    return account, execution


def create(settings, payload):
    market = load_market(settings)
    start = portfolio_start(market, payload)
    with connection(settings, write=True) as db:
        account, execution = insert_portfolio(db, market, payload, start, settings=settings)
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
                account, _ = insert_portfolio(db, market, params, day, settings=settings, is_default_suite=True)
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
            if "auto_rebalance" in updates and updates["auto_rebalance"] != bool(account["auto_rebalance"]):
                updates["auto_rebalance_since"] = (max(account["last_synced_day"] or account["start_day"], account["start_day"])
                                                   if updates["auto_rebalance"] else None)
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
    conflict = None
    with connection(settings, write=execute) as db:
        account = account_row(db, uid)
        plan = build_plan(db, account, market, payload, settings=settings)
        if execute:
            day = plan["trade_day"]
            if not day:
                raise HTTPException(409, plan["waiting_reason"])
            if payload.price_overrides and not payload.preview_token:
                raise HTTPException(409, "请先按覆写价重算预览")
            if ((not plan["diff_legs"] and plan["blockers"])
                    or any(b["reason"] == "missing_quote" for b in plan["blockers"])):
                conflict = {"message": "本次调仓受阻", "blockers": plan["blockers"]}
            started = db.execute("SELECT 1 FROM paper_fills WHERE portfolio_id=? LIMIT 1", (uid,)).fetchone()
            if not plan["diff_legs"] and any(b["reason"] in {"liquidity_cap", "not_constituent", "membership_unknown"}
                                             for b in plan["blockers"]):
                save_rebalance_status(db, uid, plan)
            elif not conflict or (not plan["diff_legs"] and any(
                    b["reason"] in RETRYABLE_BLOCKERS | {"missing_quote"} for b in plan["blockers"])):
                previous = account["last_synced_day"] or account["start_day"]
                gap = next((d for d in market.days if previous < d < day), None)
                if gap:
                    sync_days(db, account, market, settings=settings, automatic=False, start=gap, end=day)
                apply_corporate_actions(db, account, market, day, positions(db, uid))
                save_plan(db, account, plan, "model_signal" if started else "initial_build", payload.price_overrides)
                sync_days(db, account, market, settings=settings, automatic=False, start=day)
    if conflict:
        raise HTTPException(409, conflict)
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
            if not market.days:
                result["skipped"][uid] = "缺少已入账交易日"
                continue
            start = next((d for d in market.days if d > (account["last_synced_day"] or "")), None)
            model = market.model(account["model_key"])
            reconcile_official(db, account, model)
            repaired = repair_provisional_marks(db, account, market)
            result["nav_days_written"] += repaired
            automatic = account["auto_rebalance"] and not model.reason and bool(model.latest)
            if account["auto_rebalance"] and not automatic:
                result["skipped"][uid] = model.reason or "缺少模型信号"
            if not start:
                result["portfolios_synced"] += bool(repaired)
                continue
            fills, marked, waiting = sync_days(db, account, market, settings=settings, automatic=automatic,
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
    day = curve[-1]["day"] if curve else account["last_synced_day"] or account["start_day"]
    nav = curve[-1]["nav_cents"] if curve else account["cash_cents"]
    assets = {"股票": 0., "宽基 ETF": 0., "黄金": 0., "纳指": 0., "国债": 0., "现金": 100 * account["cash_cents"] / nav if nav else 0}
    industries, result = {}, []
    current_targets = {target.code for target in model.latest.targets} if model.latest else set()
    for p in positions(db, account["id"]).values():
        code = p["code"]
        etf = p["asset_class"] == "etf"
        mark, mark_day = market.close(day, code, etf=etf)
        value = notional(mark, p["shares"], etf) if mark is not None else None
        weight = 100 * value / nav if nav and value is not None else None
        industry = market.industry(day, code) if not etf else ""
        category = {observer.GOLD: "黄金", QDII: "纳指", observer.BOND: "国债"}.get(code, "宽基 ETF") if etf else "股票"
        if weight is not None:
            assets[category] += weight
        if not etf:
            industries[industry] = industries.get(industry, 0) + weight if weight is not None else None
        result.append(p | dict(last_price_rmb=mark / (1000 if etf else 100) if mark else None,
                               mark_day=mark_day, market_value_cents=value, weight_pct=weight,
                               valuation_status="unpriceable" if mark is None else "stale" if mark_day != day else "priced",
                               valuation_reason="缺少报价" if mark is None else "沿用旧价" if mark_day != day else None,
                               in_model_target=code in current_targets, industry=industry))
    if nav is None:
        assets = dict.fromkeys(assets)
        industries = dict.fromkeys(industries)
    return result, assets, industries


def analytics(settings, uid):
    market = load_market(settings)
    with connection(settings) as db:
        account = account_row(db, uid)
        curve = curve_rows(db, uid, market)
        trades = fill_rows(db, uid)
        model = market.model(account["model_key"])
        current, assets, industries = ledger_positions(db, account, market, model, curve)
        fifo_stats, pnl = fifo(trades, current, market.days, action_rows(db, uid))
        for p in current:
            entry = pnl.get(p["code"])
            if entry:
                p["avg_cost_rmb"] = entry["open_cost_cents"] / p["shares"] / 100
                p["unrealized_pnl_cents"] = entry["unrealized_pnl_cents"]
            else:
                # Imported opening positions can lack a FIFO acquisition journal.
                p["avg_cost_rmb"] = p["avg_cost_cents"] / 100
                value = p["market_value_cents"]
                p["unrealized_pnl_cents"] = value - p["avg_cost_cents"] * p["shares"] if value is not None else None
        ranking = sorted((p for p in pnl.values() if p["total_pnl_cents"] is not None),
                         key=lambda p: (p["total_pnl_cents"], p["code"]))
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
        curves = [curve_rows(db, uid, market) for uid in ids]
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
                nav = p["nav_cents"]
                peak = max(peak, nav) if nav is not None and peak is not None else None
                points.append(dict(day=p["day"], nav_norm=nav / capital if nav is not None and capital else None,
                                   valuation_status=p["valuation_status"], valuation_reason=p["valuation_reason"],
                                   benchmark_nav_norm=p["benchmark_nav_norm"] / benchmark
                                   if benchmark and p["benchmark_nav_norm"] else None,
                                   drawdown_pct=100 * (nav / peak - 1) if peak else None))
            overlap = [p for p in curve if p["official_model_nav_norm"]]
            gap = None
            if len(overlap) >= 2 and overlap[0]["nav_cents"] and all(p["nav_cents"] is not None for p in curve):
                first, last = overlap[0], overlap[-1]
                gap = 1e4 * (last["nav_cents"] / first["nav_cents"] -
                             last["official_model_nav_norm"] / first["official_model_nav_norm"])
            items.append(dict(portfolio=portfolio_view(db, account, market, original),
                              curve=points, metrics=performance(curve, capital, trades), official_gap_bp=gap))
    return dict(align=align, common_start_day=common_start, common_end_day=common_end, items=items)
