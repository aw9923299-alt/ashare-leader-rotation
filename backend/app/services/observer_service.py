import json
import sqlite3
from bisect import bisect_right

from research.v2 import phase15_three_pillar_observer as phase15

from ..db import read_snapshot, rows

ROUTES = ("E4M_INDCAP1", "X3_XASSET", "BLEND_60_40")
RISK_LABEL = "OBSERVATION · 下一代减震器观察盘"
ARCHIVE = "phase12_assistant_and_observer"
CUTOFF = "2026-11-20"
ANCHOR = {"cagr_pct": 13.87, "max_dd_pct": -10.93, "calmar": 1.27}


def database(settings):
    return settings.shadow_dir / "observer_v12" / "observer_v12.sqlite3"


def read_observer(settings, fn, default):
    path = database(settings)
    if not path.is_file():
        return default
    try:
        with read_snapshot(path) as db:
            return fn(db)
    except (sqlite3.Error, ValueError):
        return default


def flagship(db, day, capital):
    return rows(db, """SELECT code,name,asset,industry,shares,market_value_cents FROM holdings
                        WHERE day=? AND account='E4M' AND capital=? ORDER BY asset,code""", (day, capital))


def industry_count(holdings):
    return len({row["industry"] for row in holdings if row["asset"] == "stock" and row["industry"]})


def latest_lines(db, capital):
    snapshots = rows(db, """SELECT * FROM daily AS d WHERE capital=? AND
                           day=(SELECT MAX(day) FROM daily WHERE capital=d.capital AND route=d.route)""", (capital,))
    status = db.execute("SELECT payload FROM sync_status WHERE id=1").fetchone()
    targets = {route: json.loads(payload) for route, payload in db.execute("SELECT route, payload FROM targets")}
    return ({row["route"]: row for row in snapshots}, json.loads(status[0]) if status else {}, targets)


def summary(settings, capital):
    from .research_service import phase12_archive

    with read_snapshot(settings.database) as db:
        as_of = db.execute("SELECT MAX(day) FROM sessions").fetchone()[0]
        live = flagship(db, as_of, capital)
    snapshots, sync, targets = read_observer(settings, lambda db: latest_lines(db, capital), ({}, {}, {}))
    cutoff = sync.get("xasset_quotes_as_of", CUTOFF)
    synced = bool(as_of and cutoff >= as_of)
    lines = []
    for route in ROUTES:
        row = snapshots.get(route, {})
        positions = json.loads(row.get("holdings", "[]"))
        status = ("pending_sidecar_sync" if route != ROUTES[0] and not synced else
                  "observing" if row.get("day") == as_of and as_of else "awaiting_local_replay")
        lines.append(dict(route=route, risk_label=RISK_LABEL, status=status, as_of=row.get("day"),
                          nav_cents=row.get("nav_cents"), cash_cents=row.get("cash_cents"), holdings=positions,
                          targets=targets.get(route, []), stock_industry_count=industry_count(positions),
                          history=phase12_archive(settings, capital=capital, route=route)))
    return dict(as_of_session=as_of, capital_rmb=capital,
                xasset_quotes_status="synced" if synced else "pending_sidecar_sync", xasset_quotes_as_of=cutoff,
                lines=lines, flagship_holdings=live, flagship_stock_industry_count=industry_count(live),
                phase10_oos_anchor=ANCHOR, three_pillar=three_pillar(settings, capital, as_of))


def nav(settings, capital):
    points = read_observer(settings, lambda db: rows(db, """
        SELECT route,day,nav_cents,cash_cents FROM daily WHERE capital=? ORDER BY day,route
        """, (capital,)), [])
    with read_snapshot(settings.database) as db:
        as_of = db.execute("SELECT MAX(day) FROM sessions").fetchone()[0]
    return dict(capital_rmb=capital, points=points, three_pillar=three_pillar(settings, capital, as_of, include_nav=True),
                status="已入账的观察盘净值" if points else "观察盘尚无已入账的前瞻净值")


def tip(settings, capital, as_of):
    pillar = three_pillar(settings, capital, as_of)
    weights = " / ".join(f"{a['name']} {a['weight_pct']:.1f}%" for a in pillar["macro_allocations"])
    due = pillar["next_monthly_rebalance_day"]
    time = f"（下次月末信号 {due}）" if due else ""
    sync = "。侧车报价待同步" if pillar["xasset_quotes_status"] == "pending_sidecar_sync" else ""
    qdii = "。买入纳指 ETF 前请先核对券商 IOPV 溢价率" if pillar["qdii_premium_notice"] else ""
    return f"下一代三柱 60/40 观察盘，40% 全球压舱当前目标为 {weights}{time}{sync}{qdii}。"


def three_pillar(settings, capital, as_of, *, include_nav=False):
    from .market_service import market_view
    from research.v2.phase14_books import ETFMomentum, macro_weights

    import numpy as np

    path = phase15.journal_path(settings.shadow_dir, settings.database)
    points, meta = [], {}
    if path.is_file():
        with read_snapshot(path) as db:
            points = rows(db, "SELECT route,day,nav_cents,cash_cents FROM daily WHERE capital=? ORDER BY day,route", (capital,))
            state = db.execute("SELECT payload FROM metadata WHERE id=1").fetchone()
            meta = json.loads(state[0]) if state else {}
    calendar = phase15.trade_calendar(settings.database)
    view = market_view(settings)
    focus = as_of or CUTOFF
    from scripts.collect_xasset_sidecar import CROSS_CODES

    coverage = [dict(code=c, latest_verified_day=view.fund_dates[np.flatnonzero(
        view.fund_opened[:, view.fund_cols[c]])[-1]]) for c in CROSS_CODES]
    cutoff = min(row["latest_verified_day"] for row in coverage)
    synced = cutoff >= focus and cutoff > CUTOFF and meta.get("xasset_quotes_status") == "synced"
    sync = "synced" if synced else "pending_sidecar_sync"
    base_tape = phase15.signed_funds()[3]
    allocations = meta.get("macro_allocations") or phase15.current_targets(base_tape, base_tape.month_end)
    # A standalone ETF sync can arrive before the same session's six-line stock package.
    ends = sorted(set(phase15.calendar_ends(calendar)) & set(view.fund_dates))
    if ends and allocations[0]["as_of"] < ends[-1] <= cutoff:
        i = bisect_right(view.fund_dates, ends[-1]) - 1
        adjusted = view.etf["close"] * view.etf["adj_factor"]
        momentum = ETFMomentum(adjusted, view.fund_opened)
        weights = macro_weights(phase15.MACRO, momentum, i, view.funds)
        allocations = []
        for code, name in phase15.MACRO_NAMES.items():
            col = view.fund_cols[code]
            allocations.append(dict(code=code, name=name, as_of=ends[-1], weight_pct=100 * weights.get(col, 0),
                                    **phase15.momentum_metrics(momentum, i, col)))
    anchor = phase15.anchors(settings.reports_dir, capital)
    lines, tickets = [], []
    reference = meta.get("reference", {})
    next_index = bisect_right(calendar, focus)
    opening = calendar[next_index] if next_index < len(calendar) else None
    qdii = phase15.NOTICE if any(a["code"] == phase15.NASDAQ and a["weight_pct"] > 0 for a in allocations) else None
    for route in phase15.ROUTES:
        v3 = route == phase15.V3
        key = f"{route}/{capital}"
        series = [row for row in points if row["route"] == route]
        latest = series[-1] if series else {}
        observing = synced and latest.get("day") == focus
        peak, max_dd = capital * 100, 0.0
        for point in series:
            peak = max(peak, point["nav_cents"])
            max_dd = min(max_dd, 100 * (point["nav_cents"] / peak - 1))
        state = reference.get("v3", {}).get(key, {}) if v3 and observing and reference.get("as_of") == focus else {}
        v3_fields = {name: state.get(name) for name in ("weak_bond_active", "attack_target_comparison")} if v3 else {}
        label = phase15.V3_LABEL if v3 else phase15.RISK_LABEL
        lines.append(dict(route=route, risk_label=label, anchors=anchor[route],
                          status="observing" if observing else "awaiting_local_replay" if synced else sync,
                          as_of=latest.get("day") if observing else None, nav_cents=latest["nav_cents"] if observing else None,
                          cumulative_return_pct=100 * (latest["nav_cents"] / (capital * 100) - 1) if observing else None,
                          max_drawdown_pct=max_dd if observing else None, forward_sessions=len(series) if observing else None,
                          **v3_fields))
        items = reference.get("items", {}).get(key, []) if observing else []
        if v3:
            v3_fields["next_open_attack_target_comparison"] = state.get("next_open_attack_target_comparison")
        tickets.append(dict(route=route, label=phase15.V3_LABEL if v3 else phase15.TICKET_LABEL,
                            status=("ready" if items else "no_orders_due") if observing else "pending_sidecar_sync",
                            as_of=focus, opening_day=opening, items=items, qdii_premium_notice=qdii, **v3_fields))
    return dict(primary_key=phase15.PRIMARY, low_vol_key=phase15.LOW_VOL, macro_key=phase15.MACRO, v3_key=phase15.V3,
                xasset_quotes_status=sync, xasset_quotes_as_of=cutoff, etf_coverage=coverage, lines=lines,
                macro_allocations=allocations, next_monthly_rebalance_day=next(
                    (d for d in phase15.calendar_ends(calendar) if d > max(focus, allocations[0]["as_of"])), None),
                qdii_premium_notice=qdii,
                reference_tickets=tickets, friction=phase15.FRICTION, points=points if include_nav else [])
