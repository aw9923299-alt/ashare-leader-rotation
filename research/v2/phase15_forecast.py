"""Score the registered macro basket at the next monthly close."""
from contextlib import closing
from math import fsum
import json
import sqlite3

import numpy as np

from research.pit import forward_session as fs
from research.v2 import phase15_three_pillar_observer as observer
from research.v2.phase12_accuracy import SCHEMA, db_path, encode
from research.v2.phase14_books import ETFMomentum, macro_weights

TABLE = """CREATE TABLE IF NOT EXISTS macro_monthly (
    route TEXT NOT NULL, day TEXT NOT NULL, prediction TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY(route,day));
CREATE TABLE IF NOT EXISTS macro_baselines (
    route TEXT NOT NULL, window TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(route,window));"""


def monthly_records(view, calendar):
    """Match the Phase 14 weighted close-to-close excess versus equal-weight ETF5."""
    dates = {day: i for i, day in enumerate(view.fund_dates)}
    adjusted = view.etf["close"] * view.etf["adj_factor"]
    momentum = ETFMomentum(adjusted, view.fund_opened)
    legs = tuple(view.fund_cols[c] for c in observer.MACRO_CODES)
    peers = tuple(i for i, c in enumerate(view.funds) if c not in view.xmanifest["verified_sidecar_codes"])
    month_ends = [day for day in observer.calendar_ends(calendar) if day > fs.FREEZE]
    for index, day in enumerate(month_ends):
        if day not in dates:
            break
        i = dates[day]
        if not view.fund_opened[i, [*legs, *peers]].all():
            continue
        weights = macro_weights(observer.MACRO, momentum, i, view.funds)
        due = month_ends[index + 1] if index + 1 < len(month_ends) else None
        prediction = dict(day=day, target_weights_pct={view.funds[c]: 100*w for c, w in weights.items()})
        row = dict(prediction, due_day=due, status="pending_maturity",
                   month_return_pct=None, month_excess_pp=None, won=None)
        if due in dates:
            j = dates[due]
            columns = [*weights, *peers]
            if view.fund_opened[j, columns].all() and (adjusted[i, columns] > 0).all():
                returns = adjusted[j, columns] / adjusted[i, columns] - 1
                outcome = 100 * fsum(w * r for w, r in zip(weights.values(), returns[:len(weights)], strict=True))
                excess = outcome - 100 * float(np.mean(returns[len(weights):]))
                row.update(status="matured", month_return_pct=outcome, month_excess_pp=excess, won=excess > 0)
            else:
                row["status"] = "data_unavailable"
        yield prediction, row


def refresh(settings):
    from backend.app.services.market_service import market_view

    path = db_path(settings)
    calendar = observer.trade_calendar(settings.database)
    records = list(monthly_records(market_view(settings), calendar))
    signed = observer.anchors(settings.reports_dir)[observer.MACRO]
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.executescript(SCHEMA + TABLE)
        with db:
            db.execute("BEGIN IMMEDIATE")
            for window in ("W1", "OOS"):
                payload = encode(signed[window])
                prior = db.execute("SELECT payload FROM macro_baselines WHERE route=? AND window=?",
                                   (observer.MACRO, window)).fetchone()
                fs.require(not prior or prior[0] == payload, "全球压舱签发胜率基线发生变化")
                db.execute("INSERT OR IGNORE INTO macro_baselines VALUES(?,?,?)", (observer.MACRO, window, payload))
            for prediction, row in records:
                day = row["day"]
                prior = db.execute("SELECT prediction,result FROM macro_monthly WHERE route=? AND day=?",
                                   (observer.MACRO, day)).fetchone()
                if prior:
                    fs.require(prior[0] == encode(prediction), "已登记的全球压舱信号发生变化")
                    if json.loads(prior[1])["status"] == "matured":
                        fs.require(prior[1] == encode(row), "已到期的全球压舱评分发生变化")
                db.execute("INSERT INTO macro_monthly VALUES(?,?,?,?) ON CONFLICT(route,day) "
                           "DO UPDATE SET result=excluded.result WHERE result!=excluded.result",
                           (observer.MACRO, day, encode(prediction), encode(row)))
    return dict(macro_signals=len(records), market_http_requests=0)
