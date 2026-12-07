"""Independent manual wallet. Shadow data is always accessed through read_snapshot."""
from bisect import bisect_right
from contextlib import closing
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from math import sqrt
from pathlib import Path
import sqlite3
from statistics import stdev
from threading import RLock
from uuid import uuid4

from fastapi import HTTPException

from core.integrity import IntegrityError
from research.pit.forward_session import CN

from ..db import read_snapshot
from .market_service import market_view

WALLET_LOCK = RLock()
MAX_SQLITE_CENTS = (1 << 63) - 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (day TEXT PRIMARY KEY, cash_cents INTEGER NOT NULL CHECK(cash_cents >= 0));
CREATE TABLE IF NOT EXISTS positions (
    day TEXT NOT NULL REFERENCES snapshots(day) ON DELETE CASCADE,
    code TEXT NOT NULL, shares INTEGER NOT NULL CHECK(shares > 0), avg_cost REAL NOT NULL CHECK(avg_cost >= 0),
    PRIMARY KEY(day,code)
);
CREATE TABLE IF NOT EXISTS futures_snapshots (
    day TEXT PRIMARY KEY,
    equity_cents INTEGER NOT NULL CHECK(equity_cents >= 0),
    available_cents INTEGER NOT NULL CHECK(available_cents >= 0),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS futures_positions (
    day TEXT NOT NULL REFERENCES futures_snapshots(day) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL,
    exchange TEXT NOT NULL CHECK(exchange IN ('SHFE','DCE','CZCE','CFFEX','INE','GFEX')),
    direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT')),
    lots INTEGER NOT NULL CHECK(lots > 0),
    multiplier REAL NOT NULL CHECK(multiplier > 0),
    margin_rate_pct REAL NOT NULL CHECK(margin_rate_pct > 0 AND margin_rate_pct <= 100),
    avg_cost REAL NOT NULL CHECK(avg_cost >= 0),
    reference_price REAL CHECK(reference_price > 0),
    expiry_date TEXT,
    reference_day TEXT,
    PRIMARY KEY(day, symbol, direction)
);

CREATE TABLE IF NOT EXISTS trade_plans (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    target_day TEXT,
    asset_class TEXT NOT NULL CHECK(asset_class IN ('cn_equity','cn_etf','cn_future')),
    symbol TEXT NOT NULL,
    name TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL','OPEN_LONG','CLOSE_LONG','OPEN_SHORT','CLOSE_SHORT')),
    quantity INTEGER NOT NULL CHECK(quantity > 0),
    reference_price REAL NOT NULL CHECK(reference_price > 0),
    estimated_cash_cents INTEGER NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('model_signal','what_if','manual')),
    rationale TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('pending','checked','executed','cancelled')) DEFAULT 'pending',
    executed_price REAL,
    executed_at TEXT,
    executed_quantity INTEGER
);

CREATE INDEX IF NOT EXISTS idx_trade_plans_status_day
    ON trade_plans(status, target_day, created_at);
"""


def isolated_sqlite_path(root, directory, filename, protected):
    folder = root / directory
    path = folder / filename
    if folder.resolve().parent != root.resolve():
        raise IntegrityError("SQLite directory leaves the configured runtime directory")
    for item in (folder, path, Path(str(path) + "-wal"), Path(str(path) + "-shm"), Path(str(path) + "-journal")):
        if item.is_symlink() or (item.exists() and item.resolve() != item.absolute()):
            raise IntegrityError("SQLite storage refuses linked paths")
        if item.is_file() and (item.stat().st_nlink != 1 or
                               any(other.is_file() and item.samefile(other) for other in protected)):
            raise IntegrityError("SQLite storage must not alias a protected ledger")
    return path.absolute()


def wallet_path(settings):
    return isolated_sqlite_path(settings.shadow_dir, "wallet", "wallet_user.sqlite3", (settings.database,))


def wallet_connection(path, *, write):
    if write:
        path.parent.mkdir(exist_ok=True)
    mode = "rwc" if write else "rw"
    db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=20)
    try:
        # Single-worker access keeps the WAL index in memory on Desktop bind mounts.
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        if write:
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise sqlite3.OperationalError("wallet WAL unavailable")
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
        else:
            db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise


def cents(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def save(settings, snapshot):
    if snapshot.day > datetime.now(CN).date():
        raise HTTPException(422, "snapshot date cannot be in the future")
    day = snapshot.day.isoformat()
    with WALLET_LOCK, closing(wallet_connection(wallet_path(settings), write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO snapshots VALUES (?,?) ON CONFLICT(day) DO UPDATE SET cash_cents=excluded.cash_cents",
                   (day, cents(snapshot.cash_rmb)))
        db.execute("DELETE FROM positions WHERE day=?", (day,))
        db.executemany("INSERT INTO positions VALUES (?,?,?,?)",
                       [(day, p.code, p.shares, p.avg_cost) for p in snapshot.positions])
    return dict(day=day, status="saved")


def delete(settings, day):
    path = wallet_path(settings)
    if not path.exists():
        raise HTTPException(404, "wallet snapshot not found")
    with WALLET_LOCK, closing(wallet_connection(path, write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("DELETE FROM snapshots WHERE day=?", (day,)).rowcount:
            raise HTTPException(404, "wallet snapshot not found")
    return dict(day=day, status="deleted")


def empty(benchmark, capital):
    return dict(snapshot_day=None, as_of=None, benchmark_account=benchmark, capital_rmb=capital,
                cash_rmb=None, nav_rmb=None, benchmark_nav_rmb=None, tracked_interval_count=0,
                tracking_error_pp=None, excess_return_pp=None, cash_gap_pp=None,
                positions=[], differences=[], points=[])


def mark(view, code, i):
    if i < 0 or (code not in view.cols and code not in view.fund_cols):
        return None, None
    return view.price(code, i)


def value(view, positions, cash, i):
    data = []
    unpriced = False
    for code, shares, cost in positions:
        price, dated = mark(view, code, i)
        if price is None:
            unpriced = True
        data.append(dict(code=code, shares=shares, avg_cost=cost, close=price, price_as_of=dated,
                         name=view.names.get(code, (code, ""))[0],
                         market_value_rmb=cents(price * shares)/100 if price is not None else None,
                         unrealized_pnl_rmb=cents((price - cost) * shares)/100 if price is not None and cost > 0 else None,
                         unrealized_pnl_pct=100 * (price / cost - 1) if price is not None and cost > 0 else None))
    nav = None if unpriced else cash + sum(r["market_value_rmb"] for r in data)
    for row in data:
        row["weight_pct"] = 100 * row["market_value_rmb"] / nav if nav else None
    return nav, data


def tracking(view, pairs):
    """Annualized dispersion of active daily returns on adjacent matched sessions."""
    active = []
    for (a, nav0, model0), (b, nav1, model1) in zip(pairs, pairs[1:]):
        if bisect_right(view.dates, b) - bisect_right(view.dates, a) == 1 and nav0 > 0 and model0 > 0:
            active.append(nav1 / nav0 - model1 / model0)
    error = 100 * sqrt(252) * stdev(active) if len(active) >= 2 else None
    excess = None
    if len(pairs) >= 2 and pairs[0][1] > 0 and pairs[0][2] > 0:
        excess = 100 * (pairs[-1][1] / pairs[0][1] - pairs[-1][2] / pairs[0][2])
    return len(active), error, excess


def summary(settings, benchmark, capital):
    path = wallet_path(settings)
    result = empty(benchmark, capital)
    if not path.exists():
        return result
    with WALLET_LOCK, closing(wallet_connection(path, write=False)) as db:
        db.row_factory = sqlite3.Row
        snapshots = list(db.execute("SELECT day,cash_cents FROM snapshots ORDER BY day"))
        if not snapshots:
            return result
        holdings = {row["day"]: [] for row in snapshots}
        for day, code, shares, cost in db.execute("SELECT day,code,shares,avg_cost FROM positions ORDER BY day,code"):
            holdings[day].append((code, shares, cost))
    view = market_view(settings)
    latest, cash_cents = snapshots[-1]
    latest_index = bisect_right(view.dates, latest) - 1
    current_day = view.dates[latest_index] if latest_index >= 0 else None
    with read_snapshot(settings.database) as db:
        bench = {r["day"]: (r["nav_cents"]/100, r["cash_cents"]/100)
                 for r in db.execute("SELECT day,nav_cents,cash_cents FROM daily WHERE account=? AND capital=? ORDER BY day",
                                     (benchmark, int(capital)))}
        peer = {r["code"]: (r["shares"], r["market_value_cents"]/100) for r in db.execute(
            "SELECT code,shares,market_value_cents FROM holdings WHERE day=? AND account=? AND capital=?",
            (current_day, benchmark, int(capital)))}
    points, by_session = [], {}
    for day, snapshot_cash in snapshots:
        index = bisect_right(view.dates, day) - 1
        session = view.dates[index] if index >= 0 else None
        nav, _ = value(view, holdings[day], snapshot_cash / 100, index)
        ref, _ = bench.get(session, (None, None))
        points.append(dict(day=day, wallet_nav_rmb=nav, shadow_nav_rmb=ref))
        if session is not None:
            by_session[session] = (session, nav, ref)
    count, error, excess = tracking(
        view, [pair for pair in by_session.values() if pair[1] is not None and pair[2] is not None],
    )
    first_wallet = next((p["wallet_nav_rmb"] for p in points if p["wallet_nav_rmb"]), None)
    first_shadow = next((p["shadow_nav_rmb"] for p in points if p["shadow_nav_rmb"]), None)
    for point in points:
        for name, base in (("wallet", first_wallet), ("shadow", first_shadow)):
            v = point[name + "_nav_rmb"]
            point[name + "_return_pct"] = 100 * (v/base - 1) if v is not None and base else None
    cash = cash_cents / 100
    nav, positions = value(view, holdings[latest], cash, latest_index)
    for position in positions:
        position.pop("unrealized_pnl_pct")  # Keep the historical WalletPosition contract.
    ref_nav, ref_cash = bench.get(current_day, (None, None))
    actual = {r["code"]:r for r in positions}
    diff = []
    for code in sorted(actual.keys() | peer.keys()):
        record = actual.get(code, {})
        shares = record.get("shares", 0)
        ref_shares, ref_value = peer.get(code, (0, 0))
        kind = "extra" if not ref_shares else "missing" if not shares else "quantity" if shares != ref_shares else "matched"
        diff.append(dict(code=code, name=view.names.get(code,(code,""))[0], actual_shares=shares,
                         benchmark_shares=ref_shares, share_gap=shares-ref_shares,
                         actual_weight_pct=record.get("weight_pct") if shares else 0.,
                         benchmark_weight_pct=100*ref_value/ref_nav if ref_nav else None, kind=kind))
    return dict(result, snapshot_day=latest, as_of=current_day, cash_rmb=cash, nav_rmb=nav,
                benchmark_nav_rmb=ref_nav, tracking_error_pp=error, tracked_interval_count=count,
                excess_return_pp=excess, cash_gap_pp=100*(cash/nav-ref_cash/ref_nav) if nav and ref_nav else None,
                positions=positions, differences=diff, points=points)

def snapshot_at(db, table, day=None):
    if day is None:
        return db.execute(f"SELECT * FROM {table} ORDER BY day DESC LIMIT 1").fetchone()
    return db.execute(f"SELECT * FROM {table} WHERE day<=? ORDER BY day DESC LIMIT 1", (day,)).fetchone()


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def latest_snapshots(settings):
    with WALLET_LOCK:
        path = wallet_path(settings)
        if not path.is_file():
            return None, [], None, []
        with closing(wallet_connection(path, write=False)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            stock = snapshot_at(db, "snapshots")
            stocks = [] if stock is None else list(db.execute(
                "SELECT code,shares,avg_cost FROM positions WHERE day=? ORDER BY code", (stock["day"],)))
            future = snapshot_at(db, "futures_snapshots") if has_table(db, "futures_snapshots") else None
            futures = [] if future is None else list(db.execute(
                "SELECT * FROM futures_positions WHERE day=? ORDER BY symbol,direction", (future["day"],)))
            return stock, stocks, future, futures


def save_futures_snapshot(settings, snapshot):
    now = datetime.now(CN)
    if snapshot.day > now.date():
        raise HTTPException(422, "snapshot date cannot be in the future")
    day = snapshot.day.isoformat()
    with WALLET_LOCK, closing(wallet_connection(wallet_path(settings), write=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT INTO futures_snapshots VALUES (?,?,?,?) ON CONFLICT(day) DO UPDATE SET
                      equity_cents=excluded.equity_cents, available_cents=excluded.available_cents,
                      updated_at=excluded.updated_at""",
                   (day, cents(snapshot.equity_rmb), cents(snapshot.available_rmb), now.isoformat()))
        db.execute("DELETE FROM futures_positions WHERE day=?", (day,))
        db.executemany("INSERT INTO futures_positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
            (day, p.symbol.upper(), p.name, p.exchange, p.direction, p.lots, p.multiplier, p.margin_rate_pct,
             p.avg_cost, p.reference_price, p.expiry_date.isoformat() if p.expiry_date else None,
             day if p.reference_price is not None else None) for p in snapshot.positions
        ])
    return dict(day=day, status="saved")


def patch_position_cost(settings, symbol, avg_cost, direction):
    is_future = not symbol[:6].isdigit()
    snapshots, positions, key = (("futures_snapshots", "futures_positions", "symbol") if is_future
                                 else ("snapshots", "positions", "code"))
    if not is_future and direction != "LONG":
        raise HTTPException(422, "cash equity positions only support LONG")
    with WALLET_LOCK:
        path = wallet_path(settings)
        if not path.is_file():
            raise HTTPException(404, "wallet position not found")
        with closing(wallet_connection(path, write=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = snapshot_at(db, snapshots)
            if snapshot is None:
                raise HTTPException(404, "wallet position not found")
            sql = f"UPDATE {positions} SET avg_cost=? WHERE day=? AND {key}=?"
            args = (avg_cost, snapshot[0], symbol.upper())
            if is_future:
                sql += " AND direction=?"
                args += (direction,)
            if not db.execute(sql, args).rowcount:
                raise HTTPException(404, "wallet position not found")
            return dict(day=snapshot[0], status="saved")


def plan_record(row):
    result = dict(row)
    result["estimated_cash_rmb"] = result.pop("estimated_cash_cents") / 100
    return result


def list_trade_plans(settings, scope, status=None):
    with WALLET_LOCK:
        path = wallet_path(settings)
        if not path.is_file():
            return []
        with closing(wallet_connection(path, write=False)) as db:
            if not has_table(db, "trade_plans"):
                return []
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT * FROM trade_plans WHERE (? IS NULL OR status=?)
                                 AND (?='all' OR (asset_class='cn_future')=(?='cn_future'))
                                 ORDER BY created_at DESC,id""", (status, status, scope, scope))
            return [plan_record(row) for row in rows]


def validate_plan_trade(asset, symbol, side, quantity):
    if asset == "cn_future":
        if side in ("BUY", "SELL") or symbol[:6].isdigit() or quantity > 100_000:
            raise HTTPException(422, "invalid futures symbol, side or lot quantity")
    elif not symbol[:6].isdigit() or side not in ("BUY", "SELL") or quantity % 100:
        raise HTTPException(422, "cash equity trades require BUY/SELL and multiples of 100 shares")


def plan_estimate(db, asset, symbol, side, quantity, price):
    value = Decimal(str(price)) * quantity
    if asset == "cn_future":
        snapshot = snapshot_at(db, "futures_snapshots")
        contract = futures_contract(db, snapshot, symbol, "LONG" if side.endswith("LONG") else "SHORT")
        if contract is None:
            raise HTTPException(409, "record this contract in a futures snapshot first")
        value *= Decimal(str(contract["multiplier"])) * Decimal(str(contract["margin_rate_pct"])) / 100
    amount = cents(value)
    if amount > MAX_SQLITE_CENTS:
        raise HTTPException(422, "estimated cash movement is outside wallet storage limits")
    return amount if side in ("SELL", "CLOSE_LONG", "CLOSE_SHORT") else -amount


def create_trade_plan(settings, payload):
    plan_id = str(uuid4())
    now = datetime.now(CN).isoformat()
    symbol = payload.symbol.upper()
    validate_plan_trade(payload.asset_class, symbol, payload.side, payload.quantity)
    with WALLET_LOCK, closing(wallet_connection(wallet_path(settings), write=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        estimated = plan_estimate(db, payload.asset_class, symbol, payload.side, payload.quantity,
                                  payload.reference_price)
        db.execute("""INSERT INTO trade_plans (id,created_at,updated_at,target_day,asset_class,symbol,name,side,
                      quantity,reference_price,estimated_cash_cents,source,rationale) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (plan_id, now, now, payload.target_day.isoformat() if payload.target_day else None,
                    payload.asset_class, symbol, payload.name, payload.side, payload.quantity,
                    payload.reference_price, estimated, payload.source, payload.rationale))
        return plan_record(get_plan(db, plan_id))


def get_plan(db, plan_id):
    row = db.execute("SELECT * FROM trade_plans WHERE id=?", (str(plan_id),)).fetchone()
    if row is None:
        raise HTTPException(404, "trade plan not found")
    return row


def update_trade_plan(settings, plan_id, payload):
    with WALLET_LOCK:
        path = wallet_path(settings)
        if not path.is_file():
            raise HTTPException(404, "trade plan not found")
        with closing(wallet_connection(path, write=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = get_plan(db, plan_id)
            if row["status"] in ("cancelled", "executed"):
                raise HTTPException(409, "trade plan is final")
            changes = payload.model_dump(exclude_none=True)
            quantity = changes.get("quantity", row["quantity"])
            price = changes.get("reference_price", row["reference_price"])
            estimated = row["estimated_cash_cents"]
            if quantity != row["quantity"] or price != row["reference_price"]:
                validate_plan_trade(row["asset_class"], row["symbol"], row["side"], quantity)
                estimated = plan_estimate(db, row["asset_class"], row["symbol"], row["side"], quantity, price)
            db.execute("""UPDATE trade_plans SET status=?, quantity=?, reference_price=?, rationale=?,
                          estimated_cash_cents=?, updated_at=? WHERE id=?""",
                       (changes.get("status", row["status"]), quantity, price,
                        changes.get("rationale", row["rationale"]), estimated,
                        datetime.now(CN).isoformat(), str(plan_id)))
            return plan_record(get_plan(db, plan_id))


def average_cost(old_quantity, old_cost, quantity, price):
    if not old_quantity:
        return float(price)
    if old_cost <= 0:
        return 0.0
    return float((Decimal(str(old_cost)) * old_quantity + price * quantity) / (old_quantity + quantity))


def execute_equity(db, row, day, quantity, price):
    snapshot = snapshot_at(db, "snapshots", day)
    if snapshot is None:
        raise HTTPException(409, "record a stock wallet snapshot before entering fills")
    prior = db.execute("SELECT shares,avg_cost FROM positions WHERE day=? AND code=?",
                       (snapshot["day"], row["symbol"])).fetchone()
    old_qty, old_cost = prior if prior is not None else (0, 0)
    buying = row["side"] == "BUY"
    new_qty = old_qty + (quantity if buying else -quantity)
    cash = snapshot["cash_cents"] + cents(price * (-quantity if buying else quantity))
    if new_qty < 0 or cash < 0:
        raise HTTPException(409, "insufficient shares or cash to record this fill")
    if cash > MAX_SQLITE_CENTS:
        raise HTTPException(409, "cash balance would exceed wallet storage limits")
    new_cost = average_cost(old_qty, old_cost, quantity, price) if buying else old_cost
    if snapshot["day"] != day:
        db.execute("INSERT INTO snapshots VALUES (?,?)", (day, cash))
        db.execute("INSERT INTO positions SELECT ?,code,shares,avg_cost FROM positions WHERE day=?",
                   (day, snapshot["day"]))
    else:
        db.execute("UPDATE snapshots SET cash_cents=? WHERE day=?", (cash, day))
    if new_qty:
        db.execute("""INSERT INTO positions VALUES (?,?,?,?) ON CONFLICT(day,code) DO UPDATE SET
                      shares=excluded.shares,avg_cost=excluded.avg_cost""", (day, row["symbol"], new_qty, new_cost))
    else:
        db.execute("DELETE FROM positions WHERE day=? AND code=?", (day, row["symbol"]))


def futures_contract(db, snapshot, symbol, direction):
    if snapshot is None:
        return None
    return db.execute("""SELECT * FROM futures_positions WHERE day=? AND symbol=?
                         ORDER BY direction=? DESC LIMIT 1""", (snapshot["day"], symbol, direction)).fetchone()


def execute_future(db, row, day, quantity, price, timestamp):
    snapshot = snapshot_at(db, "futures_snapshots", day)
    direction = "LONG" if row["side"].endswith("LONG") else "SHORT"
    contract = futures_contract(db, snapshot, row["symbol"], direction)
    if contract is None or contract["reference_price"] is None:
        raise HTTPException(409, "record contract metadata and reference price in the futures wallet first")
    old_qty = contract["lots"] if contract["direction"] == direction else 0
    opening = row["side"].startswith("OPEN")
    delta = quantity if opening else -quantity
    if old_qty + delta < 0:
        raise HTTPException(409, "insufficient futures lots to record this fill")
    reference = Decimal(str(contract["reference_price"]))
    multiplier = Decimal(str(contract["multiplier"]))
    margin = reference * multiplier * Decimal(str(contract["margin_rate_pct"])) / 100
    sign = 1 if direction == "LONG" else -1
    mark_change = cents((reference - price) * multiplier * delta * sign)
    equity = snapshot["equity_cents"] + mark_change
    available = snapshot["available_cents"] + mark_change - cents(margin * delta)
    if min(equity, available) < 0:
        raise HTTPException(409, "insufficient futures equity or available margin")
    if max(equity, available) > MAX_SQLITE_CENTS:
        raise HTTPException(409, "futures balance would exceed wallet storage limits")
    if snapshot["day"] != day:
        db.execute("INSERT INTO futures_snapshots VALUES (?,?,?,?)", (day, equity, available, timestamp))
        db.execute("""INSERT INTO futures_positions SELECT ?,symbol,name,exchange,direction,lots,multiplier,
                      margin_rate_pct,avg_cost,reference_price,expiry_date,reference_day
                      FROM futures_positions WHERE day=?""", (day, snapshot["day"]))
    else:
        db.execute("UPDATE futures_snapshots SET equity_cents=?,available_cents=?,updated_at=? WHERE day=?",
                   (equity, available, timestamp, day))
    new_qty = old_qty + delta
    if new_qty:
        cost = average_cost(old_qty, contract["avg_cost"], quantity, price) if opening else contract["avg_cost"]
        db.execute("""INSERT INTO futures_positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(day,symbol,direction) DO UPDATE SET lots=excluded.lots,avg_cost=excluded.avg_cost""",
                   (day, row["symbol"], contract["name"], contract["exchange"], direction, new_qty, float(multiplier),
                    contract["margin_rate_pct"], cost, float(reference), contract["expiry_date"], contract["reference_day"]))
    else:
        db.execute("DELETE FROM futures_positions WHERE day=? AND symbol=? AND direction=?",
                   (day, row["symbol"], direction))


def execute_trade_plan(settings, plan_id, payload):
    if not payload.sync_to_wallet:
        raise HTTPException(422, "a recorded fill must sync to the wallet")
    with WALLET_LOCK:
        path = wallet_path(settings)
        if not path.is_file():
            raise HTTPException(404, "trade plan not found")
        with closing(wallet_connection(path, write=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = get_plan(db, plan_id)
            if row["status"] in ("executed", "cancelled"):
                raise HTTPException(409, "trade plan is final")
            quantity = payload.executed_quantity if payload.executed_quantity is not None else row["quantity"]
            if quantity > row["quantity"]:
                raise HTTPException(422, "execution quantity exceeds the planned quantity")
            validate_plan_trade(row["asset_class"], row["symbol"], row["side"], quantity)
            now = datetime.now(CN)
            day = now.date().isoformat()
            timestamp = now.isoformat()
            price = Decimal(str(payload.executed_price))
            if row["asset_class"] == "cn_future":
                execute_future(db, row, day, quantity, price, timestamp)
            else:
                execute_equity(db, row, day, quantity, price)
            db.execute("""UPDATE trade_plans SET status='executed', executed_price=?, executed_at=?,
                          updated_at=?, executed_quantity=? WHERE id=?""",
                       (float(price), timestamp, timestamp, quantity, str(plan_id)))
            return plan_record(get_plan(db, plan_id))
