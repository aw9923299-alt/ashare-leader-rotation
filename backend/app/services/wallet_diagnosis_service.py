"""Read-only diagnostics based on committed market inputs and the latest wallet snapshot."""
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from itertools import combinations

import numpy as np

from ..db import read_snapshot
from .market_service import market_view, number
from .wallet_service import WALLET_LOCK, cents, mark, wallet_connection, wallet_path


def latest_wallet(settings):
    path = wallet_path(settings)
    with WALLET_LOCK:
        if not path.is_file():
            return None
        with closing(wallet_connection(path, write=False)) as db:
            db.execute("BEGIN")
            snapshot = db.execute("SELECT day,cash_cents FROM snapshots ORDER BY day DESC LIMIT 1").fetchone()
            if snapshot is None:
                return None
            day, cash = snapshot
            positions = db.execute("SELECT code,shares,avg_cost FROM positions WHERE day=? ORDER BY code", (day,))
            return day, cash, positions.fetchall()


def benchmark_holdings(settings, account, capital, as_of):
    with read_snapshot(settings.database) as db:
        daily = db.execute("""SELECT day,nav_cents FROM daily WHERE account=? AND capital=? AND day<=?
                             ORDER BY day DESC LIMIT 1""", (account, int(capital), as_of)).fetchone()
        if daily is None:
            return None, None, {}
        day, nav = daily
        positions = {row["code"]: (row["shares"], row["market_value_cents"]) for row in db.execute(
            """SELECT code,shares,market_value_cents FROM holdings WHERE account=? AND capital=? AND day=?
               AND asset IN ('stock','etf') AND shares>0""", (account, int(capital), day))}
    return day, nav, positions


def adjusted_prices(view, code, last):
    raw, opened, j = view.series(code)
    close = raw["close"][:last + 1, j]
    factor = raw["adj_factor"][:last + 1, j]
    valid = opened[:last + 1] & np.isfinite(close) & np.isfinite(factor) & (close > 0) & (factor > 0)
    prices = np.full(len(close), np.nan)
    if valid.any():
        prices[valid] = close[valid] * (factor[valid] / factor[valid][-1])
    return prices


def trend(prices):
    close = prices[np.isfinite(prices)]
    averages = {n: float(close[-n:].mean()) if len(close) >= n else None for n in (20, 60, 200)}
    ret = {f"ret_{n}d_pct": 100 * (float(close[-1] / close[-n-1]) - 1) if len(close) > n else None
           for n in (20, 60)}
    bias = {f"ma{n}_bias_pct": 100 * (float(close[-1] / mean) - 1) if mean else None
            for n, mean in averages.items()}
    short, medium, long = averages.values()
    label = "数据不足"
    if long is not None:
        if close[-1] > short > medium > long:
            label = "多头排列"
        elif close[-1] < short < medium < long:
            label = "弱势空头"
        else:
            label = "均线震荡"
    return dict(ret, **bias, trend_label=label)


def correlation(priced, lookback):
    result = dict(lookback=lookback, common_days=0, codes=[], names=[], matrix=[], high_pairs=[])
    if len(priced) < 2:
        return result
    codes, names, prices = zip(*priced)
    prices = np.column_stack(prices)
    returns = prices[1:] / prices[:-1] - 1
    common = returns[np.isfinite(returns).all(axis=1)][-lookback:]
    matrix = [[None] * len(codes) for _ in codes]
    pairs = []
    if len(common) >= 2:
        centered = common - common.mean(axis=0)
        norms = np.linalg.norm(centered, axis=0)
        valid = np.flatnonzero(np.ptp(common, axis=0) > 0)
        normalized = centered[:, valid] / norms[valid]
        coefficients = np.clip(normalized.T @ normalized, -1, 1)
        for a, i in enumerate(valid):
            matrix[i][i] = 1.0
        for a, b in combinations(range(len(valid)), 2):
            i, j, r = valid[a], valid[b], float(coefficients[a, b])
            matrix[i][j] = matrix[j][i] = r
            if r >= .65:
                pairs.append(dict(code_a=codes[i], name_a=names[i], code_b=codes[j], name_b=names[j],
                                  corr=r, common_days=len(common)))
    return dict(result, codes=codes, names=names, matrix=matrix, common_days=len(common),
                high_pairs=sorted(pairs, key=lambda p: (-p["corr"], p["code_a"], p["code_b"])))


def pct(numerator, denominator):
    return 100 * numerator / denominator if denominator else None


def concentration_alerts(biggest):
    weight = biggest.get("weight_of_nav_pct")
    if weight is None or weight < 25:
        return []
    danger = weight >= 40
    if biggest["asset"] == "etf":
        detail = "该 ETF 跟踪的市场或资产下跌时，整个账户会受到明显影响。"
    elif danger:
        detail = "一家公司突发利空就可能明显拖累整个账户，集中度越高，个股黑天鹅冲击越大。"
    else:
        detail = "单只股票的涨跌已能明显影响账户净值。"
    return [dict(level="danger" if danger else "warning", code="SINGLE_POSITION_CONCENTRATION",
                 title="严重单票集中" if danger else "单票仓位偏高",
                 detail=f'{biggest["name"]}占账户净值 {weight:.1f}%。{detail}')]


def portfolio_risk(items, cash_cents, model, model_nav, corr):
    priced = [row for row in items if row["market_value_rmb"] is not None]
    eq_cents = sum(cents(row["market_value_rmb"]) for row in priced)
    unpriced = [row["code"] for row in items if row["market_value_rmb"] is None]
    nav = None if unpriced else cash_cents + eq_cents
    cash_weight = pct(cash_cents, nav)
    by_industry = defaultdict(list)
    for row in priced:
        mv = cents(row["market_value_rmb"])
        row["weight_of_nav_pct"] = pct(mv, nav)
        row["weight_of_equity_pct"] = pct(mv, eq_cents)
        if row["weight_of_nav_pct"] is not None and row["weight_of_nav_pct"] >= 25:
            row["plain_comment"] += "，单票占比偏高，留意分散"
        by_industry[row["industry"]].append(row)
    sectors = []
    for name, rows in by_industry.items():
        total = sum(cents(r["market_value_rmb"]) for r in rows)
        sectors.append(dict(industry=name, weight_pct=pct(total, eq_cents) or 0, market_value_rmb=total / 100,
                            count=len(rows), codes=[r["code"] for r in rows]))
    sectors.sort(key=lambda row: (-row["market_value_rmb"], row["industry"]))
    industry = sectors[0] if sectors else {}
    biggest = max(priced, key=lambda row: row["market_value_rmb"], default={})
    weight = biggest.get("weight_of_nav_pct")
    alerts = concentration_alerts(biggest)
    if industry and industry["weight_pct"] >= 50:
        alerts.append(dict(level="warning", code="INDUSTRY_CONCENTRATION", title="行业集中",
                           detail=f'{industry["industry"]}占已定价持仓市值 {industry["weight_pct"]:.1f}%，行业消息可能同时影响多只持仓。'))
    if unpriced:
        alerts.append(dict(level="warning", code="UNPRICED_POSITIONS", title="部分持仓暂无可核验收盘价",
                           detail=f"{len(unpriced)} 只证券待估值。行业占比和集中度按已定价持仓计算。"))
    outside = [row for row in items if row["model_status"] == "OUTSIDE_POOL"]
    if outside:
        alerts.append(dict(level="info", code="OUTSIDE_POOL", title="持有模型池外证券",
                           detail=f"{len(outside)} 只池外证券暂无 PIT 因子数据。"))
    if cash_weight is not None and cash_weight >= 20:
        alerts.append(dict(level="info", code="HIGH_CASH", title="现金占比较高",
                           detail=f"可用现金占净值 {cash_weight:.1f}%。如需管理闲置现金，可了解场内货基 511880 或国债逆回购。"))
    if corr["high_pairs"]:
        pair = corr["high_pairs"][0]
        alerts.append(dict(level="info", code="HIGH_CORRELATION", title="部分持仓经常同涨同跌",
                           detail=f'{pair["name_a"]}与{pair["name_b"]}相关系数 {pair["corr"]:.2f}，分散效果可能有限。'))
    overlap = (sum(min(row["weight_of_nav_pct"], 100 * model[row["code"]][1] / model_nav)
                   for row in priced if row["code"] in model) if nav and model_nav else None)
    ivol_rows = [row for row in priced if row["ivol_60d_pct"] is not None]
    ivol_cents = sum(cents(row["market_value_rmb"]) for row in ivol_rows)
    hhi = sum(row["weight_of_equity_pct"] ** 2 for row in priced) if eq_cents else (None if unpriced else 0)
    return dict(total_nav_rmb=nav / 100 if nav is not None else None, equity_mv_rmb=eq_cents / 100,
                cash_rmb=cash_cents / 100, cash_pct=cash_weight, unpriced_codes=unpriced,
                max_single_position_code=biggest.get("code"), max_single_position_name=biggest.get("name"),
                max_single_position_weight_pct=weight,
                max_single_position_weight_of_equity_pct=biggest.get("weight_of_equity_pct"),
                max_industry=industry.get("industry"), max_industry_weight_pct=industry.get("weight_pct"),
                industry_breakdown=sectors, hhi_index=min(10000, hhi) if hhi is not None else None,
                model_overlap_pct=overlap, alerts=alerts,
                avg_ivol_60d_pct=sum(row["ivol_60d_pct"] * cents(row["market_value_rmb"]) for row in ivol_rows)
                / ivol_cents if ivol_cents else None, ivol_coverage_pct=pct(ivol_cents, eq_cents))


def diagnosis(settings, benchmark, capital, lookback):
    snapshot = latest_wallet(settings)
    corr = correlation([], lookback)
    result = dict(has_snapshot=False, snapshot_day=None, as_of=None, benchmark_account=benchmark,
                  benchmark_as_of=None, capital_rmb=capital, risk_summary=None, items=[], correlation=corr)
    if snapshot is None:
        return result
    day, cash, positions = snapshot
    view = market_view(settings)
    i = len(view.dates) - 1
    benchmark_day, model_nav, model = benchmark_holdings(settings, benchmark, capital, view.as_of)
    ranks, ch4, diagnostics = view.ranks(i) if any(code in view.cols for code, _, _ in positions) else ({}, {}, {})
    priced, items = [], []
    for code, shares, avg_cost in positions:
        j = view.cols.get(code)
        asset = "stock" if j is not None else "etf" if code in view.fund_cols else "unknown"
        member = j is not None and bool(view.member[i, j])
        name, industry = view.names.get(code, (code, "未分类"))
        close, price_day = mark(view, code, i)
        prices = adjusted_prices(view, code, i) if asset != "unknown" else np.empty(0)
        mv, pnl, pnl_pct = None, None, None
        if close is not None:
            priced.append((code, name, prices))
            market_value = Decimal(str(close)) * shares
            cost = Decimal(str(avg_cost)) * shares
            mv = cents(market_value) / 100
            if avg_cost > 0:
                pnl = cents(market_value - cost) / 100
                pnl_pct = float(100 * (market_value - cost) / cost)
        measures = trend(prices)
        rank = ranks.get(code, (None, None))[0]
        buffer = rank is not None and rank <= 5
        if not member and asset != "etf":
            status = "OUTSIDE_POOL"
        elif code in model:
            status = "IN_MODEL_HOLDING"
        elif buffer:
            status = "IN_MODEL_BUFFER"
        else:
            status = "IN_POOL_NOT_SELECTED"
        comment = "暂无该标的 PIT 因子数据" if not member else "当前截面暂无低估高息排名"
        if rank is not None:
            comment = f"低估高息排名第 {rank}（共 {len(ranks)} 只）"
        if measures["trend_label"] != "数据不足":
            comment += f"，{measures['trend_label']}"
        items.append(dict(code=code, name=name, **measures, asset=asset, industry=industry or "未分类",
                          shares=shares, avg_cost=avg_cost, close=close, price_as_of=price_day, market_value_rmb=mv,
                          weight_of_nav_pct=None, weight_of_equity_pct=None, unrealized_pnl_rmb=pnl,
                          unrealized_pnl_pct=pnl_pct, in_pit_pool=member,
                          pe_ttm=number(view.stock["pe_ttm"][i-1, j]) if member and i else None,
                          dv_ttm=number(view.stock["dv_ttm"][i-1, j]) if member and i else None,
                          valuediv_rank=rank, valuediv_total=len(ranks) if member else None, in_valuediv_buffer=buffer,
                          ivol_60d_pct=diagnostics.get(code, (None, None))[0], ch4_rank=ch4.get(code),
                          model_status=status, model_target_shares=model.get(code, (0, 0))[0] if benchmark_day else None,
                          plain_comment=comment))
    corr = correlation(priced, lookback)
    return dict(result, has_snapshot=True, snapshot_day=day, as_of=view.as_of, benchmark_as_of=benchmark_day,
                items=items, correlation=corr, risk_summary=portfolio_risk(items, cash, model, model_nav, corr))
