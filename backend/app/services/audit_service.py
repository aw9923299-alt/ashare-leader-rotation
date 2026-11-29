"""Read-only API projection of forecast outcomes and matched wallet cost changes."""
from collections import defaultdict
import json
from statistics import fmean

from research.v2.phase12_accuracy import HISTORY, db_path, summarize
from research.v2 import phase15_three_pillar_observer as phase15

from ..db import read_snapshot
from .observer_service import ARCHIVE
from .wallet_service import WALLET_LOCK, wallet_path


def slippage(settings, capital):
    path = wallet_path(settings)
    if not path.is_file():
        return [], []
    with WALLET_LOCK, read_snapshot(path) as wallet:
        snapshots = {day: {} for (day,) in wallet.execute("SELECT day FROM snapshots ORDER BY day")}
        for day, code, shares, cost in wallet.execute("SELECT day,code,shares,avg_cost FROM positions"):
            snapshots[day][code] = shares, cost
    with read_snapshot(settings.database) as shadow:
        days = [r[0] for r in shadow.execute("SELECT day FROM sessions ORDER BY day")]
        prior_days = dict(zip(days[1:], days[:-1], strict=True))
        fills = defaultdict(list)
        for r in shadow.execute("""SELECT day,code,shares,price_units,units_per_yuan,side FROM fills
                                  WHERE account='E4M' AND capital=? ORDER BY day,seq""", (capital,)):
            fills[r["day"], r["code"]].append(r)
    matches, monthly = [], defaultdict(list)
    for day, current in snapshots.items():
        previous = snapshots.get(prior_days.get(day))
        if previous is None:
            continue
        for code, (shares, cost) in current.items():
            old_shares, old_cost = previous.get(code, (0, 0))
            delta = shares - old_shares
            trades = fills[day, code]
            if delta <= 0 or any(t["side"] != "buy" for t in trades) or sum(t["shares"] for t in trades) != delta:
                continue
            execution = (shares * cost - old_shares * old_cost) / delta
            proxy = sum(t["shares"] * t["price_units"] / t["units_per_yuan"] for t in trades) / delta
            if execution <= 0 or proxy <= 0:
                continue
            tick = 1 / trades[0]["units_per_yuan"]
            bp = (execution / proxy - 1) * 10000
            monthly[day[:7]].append(bp)
            matches.append(dict(day=day, code=code, shares=delta, wallet_cost_rmb=execution, shadow_price_rmb=proxy,
                                slippage_bp=bp, within_one_tick=abs(execution - proxy) <= tick + 1e-9))
    return matches, [dict(month=month, average_bp=fmean(bps), matches=len(bps)) for month, bps in sorted(monthly.items())]


def accuracy(settings, scope, capital):
    rows, days, macro = [], [], []
    historical_path = settings.reports_dir / ARCHIVE / HISTORY
    if scope in ("all", "historical") and historical_path.is_file():
        from .research_service import _archive, checked_archive
        expected = _archive(historical_path.with_name("phase12_manifest.json"))["report_sha256"].get(HISTORY)
        historical = checked_archive(historical_path, expected)
        rows.extend(historical["results_by_capital"].get(str(capital), []))
        days.append(historical["as_of"])
    if scope in ("all", "live"):
        path = db_path(settings)
        if path.is_file():
            with read_snapshot(path) as db:
                rows.extend(json.loads(result) for (result,) in db.execute(
                    "SELECT result FROM forecasts WHERE capital=? ORDER BY day,id", (capital,)))
                state = db.execute("SELECT as_of FROM metadata WHERE id=1").fetchone()
                if state:
                    days.append(state[0])
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='macro_monthly'").fetchone():
                    macro = [json.loads(row[0]) for row in db.execute(
                        "SELECT result FROM macro_monthly WHERE route=? ORDER BY day DESC", (phase15.MACRO,))]
    matches, months = slippage(settings, capital) if scope != "historical" else ([], [])
    result = summarize(rows)
    for field in ("recent_signals", "recent_swaps"):
        result[field] = [dict(row, assessment=assessment(row)) for row in result[field]]
    signed = phase15.anchors(settings.reports_dir)[phase15.MACRO]
    matured = [row["won"] for row in macro if row["status"] == "matured"]
    macro_accuracy = dict(route=phase15.MACRO, w1_hit_rate_pct=signed["W1"]["etf_hit_rate_pct"],
                          oos_hit_rate_pct=signed["OOS"]["etf_hit_rate_pct"],
                          live_hit_rate_pct=100 * fmean(matured) if matured else None,
                          matured_count=len(matured), records=macro[:30])
    return dict(scope=scope, capital_rmb=capital, as_of=max(days, default=None), **result, macro_accuracy=macro_accuracy,
                live_slippage_avg_bp=fmean(r["slippage_bp"] for r in matches) if matches else None,
                recent_slippage=matches[-30:][::-1], monthly_slippage=months)


def assessment(row):
    if row["status"] == "pending_maturity":
        return "待月末到期" if row["kind"] in ("etf5", "x3") else "待满 20 日到期"
    if row["status"] == "data_unavailable":
        return "到期 · 可核验数据不足"
    alpha = row.get("swap_alpha_20d_pp")
    if alpha is not None:
        return "换出躲坑" if alpha > 0 else "换出卖飞" if alpha < 0 else "换仓持平"
    excess = row.get("month_excess_pp", row["excess_20d_pp"])
    if excess is not None:
        return "跑赢基准" if excess > 0 else "跑输基准" if excess < 0 else "与基准持平"
    return "已到期评分"
