"""Personal portfolio analysis using signed PIT inputs and local wallet snapshots."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
from json import loads
from statistics import median

from fastapi import HTTPException

from research.pit.forward_session import CN
from research.v2.phase10_factors import sample_mean

from ..db import read_snapshot
from .futures_adapter import ManualFuturesProvider, ROLLOVER_WARN_DAYS, evaluate_futures_position
from .market_service import market_view, number
from .overheat_lock_service import position_overheat_hint
from .phase22_extremes_service import equity_extremes_hint, pool_extremes_scan
from .shadow_service import risk_snapshot
from .wallet_diagnosis_service import adjusted_prices, benchmark_holdings, pct, trend
from . import wallet_service as wallet
from .wallet_service import cents, latest_snapshots, list_trade_plans, value

BASE_CAPITAL = 450_000
BENCHMARK = "E4M"
SINGLE_LIMIT = 25
SINGLE_DANGER_LIMIT = 40.0
CORE_MODEL_STATUSES = ("IN_MODEL_HOLDING", "IN_MODEL_BUFFER")
INDUSTRY_LIMIT = 50
DIMENSIONS = (
    ("valuation", "低估分位", 25, "倍", "PE 越低，分位越高。"),
    ("dividend", "股息优势", 25, "%", "股息率越高，分位越高。"),
    ("ivol", "独立低波", 20, "%", "60 日特质波动率越低，分位越高。"),
    ("trend", "均线趋势", 20, "", "前复权收盘与 MA20、MA60、MA200 的排列。"),
    ("liquidity", "成交流动性", 10, " 万元", "最近 20 个交易日的日均成交额。"),
)
ACTIONS = dict(HOLD="继续持有", TRIM="建议减仓", REPLACE="考虑替换", ADD="关注加仓",
               WATCH="继续观察", ROLLOVER="检查换月")


def weighted(rows):
    usable = [(score, weight) for score, weight in rows if score is not None and weight is not None and weight > 0]
    total = sum(weight for _, weight in usable)
    return round(sum(score * weight for score, weight in usable) / total, 4) if total else None


def percentile(value, distribution):
    if value is None or not distribution:
        return None
    below = sum(other < value for other in distribution)
    equal = sum(other == value for other in distribution)
    return round(100 * (below + equal / 2) / len(distribution), 4)


def trend_score(measures):
    label = measures["trend_label"]
    band = {"多头排列": (82, 70, 96), "均线震荡": (55, 40, 68), "弱势空头": (26, 10, 38)}.get(label)
    if band is None:
        return None
    base, low, high = band
    return round(min(high, max(low, base + (measures["ma20_bias_pct"] or 0))), 4)


class EquityFactors:
    def __init__(self, view, holdings):
        self.view = view
        self.index = len(view.dates) - 1
        self.ranks, _, diagnostics = view.ranks(self.index)
        self.pool = {code for code, j in view.cols.items() if view.member[self.index, j]}
        i = self.index
        self.raw = {}
        for panel, cols, codes in (
            (view.stock, view.cols, self.pool | (holdings.keys() & view.cols.keys())),
            (view.etf, view.fund_cols, set(view.fund_cols)),
        ):
            avg = sample_mean(panel["amount"][max(0, i - 19):i + 1], 15) * 1000
            for code in codes:
                j = cols[code]
                member = code in self.pool and i > 0
                pe = number(panel["pe_ttm"][i - 1, j]) if member else None
                dv = number(panel["dv_ttm"][i - 1, j]) if member else None
                ivol = diagnostics.get(code, (None, None))[0]
                measures = trend(adjusted_prices(view, code, i))
                self.raw[code] = (pe if pe and pe > 0 else None, dv, ivol, measures, number(avg[j]))
        self.distributions = {key: [] for key, *_ in DIMENSIONS}
        bucket = self.distributions
        for code in self.pool:
            pe, dv, ivol, _, amount = self.raw[code]
            for key, val in zip(("valuation", "dividend", "ivol", "liquidity"),
                                (-pe if pe else None, dv, -ivol if ivol is not None else None, amount)):
                if val is not None:
                    bucket[key].append(val)
        self.base = {code: self.base_dimensions(code) for code in self.raw}
        self.medians, self.portfolio = {}, {}
        for i, (key, *_) in enumerate(DIMENSIONS):
            scores = [self.base[code][i]["score"] for code in self.pool if self.base[code][i]["score"] is not None]
            self.medians[key] = median(scores) if scores else None
            self.portfolio[key] = weighted((self.base[code][i]["score"], weight)
                                           for code, weight in holdings.items() if code in self.base)
        self.scores = {code: weighted((row["score"], config[2]) for row, config in zip(rows, DIMENSIONS))
                       for code, rows in self.base.items()}

    def base_dimensions(self, code):
        pe, dv, ivol, measures, amount = self.raw.get(code, (None, None, None, {"trend_label": "数据不足"}, None))
        result = []
        for (key, label, _, unit, note), raw in zip(DIMENSIONS, (pe, dv, ivol, measures, amount)):
            if key == "trend":
                score = trend_score(raw)
                rank = None
                display = raw["trend_label"]
            else:
                factor = -raw if raw is not None and key in ("valuation", "ivol") else raw
                rank = score = percentile(factor, self.distributions[key])
                display = "暂无数据" if raw is None else f"{raw / (10000 if key == 'liquidity' else 1):,.2f}{unit}"
            status = "na" if score is None else "pass" if score >= 65 else "warn" if score < 35 else "neutral"
            result.append(dict(key=key, label=label, score=score, percentile=rank, status=status,
                               raw_display=display, note=note))
        return result

    def dimensions(self, code):
        return [dict(row, universe_median_score=self.medians[row["key"]],
                     portfolio_avg_score=self.portfolio[row["key"]])
                for row in (self.base[code] if code in self.base else self.base_dimensions(code))]

    def ivol(self, code):
        return self.raw[code][2] if code in self.raw else None


@dataclass
class Portfolio:
    as_of: str | None
    stock_snapshot: object
    futures_snapshot: object
    stock_nav: float | None
    rows: list
    factors: EquityFactors | None
    model_nav: int | None
    model: dict
    futures_dimensions: dict


def build_portfolio(settings, *, equity=True):
    stock, holdings, future, contracts = latest_snapshots(settings)
    stock_nav, cash, rows, factors, model_nav, model, as_of = None, None, [], None, None, {}, None
    if equity:
        view = market_view(settings)
        as_of = view.as_of
        i = len(view.dates) - 1
        if stock is not None:
            cash = stock["cash_cents"] / 100
            stock_nav, inputs = value(view, holdings, cash, i)
        else:
            inputs = []
        factors = EquityFactors(view, {row["code"]: row["market_value_rmb"] for row in inputs})
        _, model_nav, model = benchmark_holdings(settings, BENCHMARK, BASE_CAPITAL, as_of)
        for row in inputs:
            code = row["code"]
            score = factors.scores.get(code)
            rank = factors.ranks.get(code, (None,))[0]
            status = ("IN_MODEL_HOLDING" if code in model else "IN_MODEL_BUFFER" if rank and rank <= 5
                      else "IN_POOL_NOT_SELECTED" if code in factors.pool or code in view.fund_cols else "OUTSIDE_POOL")
            action = ("WATCH" if score is None else "HOLD" if status in CORE_MODEL_STATUSES
                      else "REPLACE" if score < 35 else "WATCH")
            tags = [r["label"] for r in sorted(factors.dimensions(code), key=lambda f: -(f["score"] or 0))
                    if r["status"] == "pass"][:2]
            rows.append(dict(
                symbol=code, direction="LONG", name=row["name"],
                industry_or_sector=view.names.get(code, (code, "未分类"))[1] or "未分类",
                asset_class="cn_etf" if code in view.fund_cols else "cn_equity", quantity=row["shares"],
                avg_cost=row["avg_cost"], cost_recorded=row["avg_cost"] > 0,
                last_price=row["close"], price_as_of=row["price_as_of"], market_value_rmb=row["market_value_rmb"],
                quote_source="signed_close" if row["close"] is not None else "unconfigured",
                unrealized_pnl_rmb=row["unrealized_pnl_rmb"], unrealized_pnl_pct=row["unrealized_pnl_pct"],
                quant_score=score, factor_tags=tags, model_status=status, action_advice=action,
                action_label=ACTIONS[action],
            ))
    today = datetime.now(CN).date()
    provider = ManualFuturesProvider(future is not None)
    futures_dimensions = {}
    for contract in contracts:
        code, direction = contract["symbol"], contract["direction"]
        expiry = date.fromisoformat(contract["expiry_date"]) if contract["expiry_date"] else None
        quote_day = date.fromisoformat(contract["reference_day"]) if contract["reference_day"] else None
        quote = provider.quote(code, contract["reference_price"], quote_day)
        measures = evaluate_futures_position(lots=contract["lots"], multiplier=contract["multiplier"],
                                             margin_rate_pct=contract["margin_rate_pct"],
                                             direction=direction, avg_cost=contract["avg_cost"],
                                             reference_price=quote.reference_price, expiry_date=expiry, today=today)
        days = measures["rollover_days_left"]
        action = "ROLLOVER" if days is not None and days <= ROLLOVER_WARN_DAYS else "WATCH"
        futures_dimensions[(code, direction)] = provider.factor_dimensions(code, direction, days,
                                                                            contract["margin_rate_pct"])
        product = code.split(".")[0].rstrip("0123456789")
        rows.append(dict(
            symbol=code, direction=direction, name=contract["name"], industry_or_sector=product,
            asset_class="cn_future", exchange=contract["exchange"], quantity=contract["lots"],
            multiplier=contract["multiplier"], margin_rate_pct=contract["margin_rate_pct"],
            avg_cost=contract["avg_cost"], cost_recorded=contract["avg_cost"] > 0,
            last_price=quote.reference_price, price_as_of=quote.price_as_of, quote_source=quote.source,
            expiry_date=expiry, quant_score=None, factor_tags=["临近到期"] if action == "ROLLOVER" else [],
            model_status="FUTURES_TRACKED", action_advice=action, action_label=ACTIONS[action], **measures,
        ))
    return Portfolio(as_of, stock, future, stock_nav, rows, factors, model_nav, model, futures_dimensions)


def is_future(row):
    return row["asset_class"] == "cn_future"


def selected(rows, scope):
    return [r for r in rows if scope == "all" or is_future(r) == (scope == "cn_future")]


def concentration(rows, equity, factors):
    sectors = defaultdict(float)
    priced = [row for row in rows if row["market_value_rmb"] is not None]
    for row in priced:
        sectors[row["industry_or_sector"]] += row["market_value_rmb"]
    largest = max(priced, key=lambda r: r["market_value_rmb"], default={})
    sector = max(sectors, key=sectors.get, default=None)
    ivol = weighted((factors.ivol(r["symbol"]), r["market_value_rmb"]) for r in priced) if factors else None
    return (pct(largest.get("market_value_rmb", 0), equity) if largest else None, largest.get("name"),
            pct(sectors[sector], equity) if sector else None, sector, ivol, sectors)


def kpis(p, scope, rows):
    stock = p.stock_snapshot if scope != "cn_future" else None
    future = p.futures_snapshot if scope != "cn_equity" else None
    stock_nav = p.stock_nav if stock is not None else None
    future_nav = future["equity_cents"] / 100 if future is not None else 0
    total = (stock_nav or 0) + future_nav if (stock is not None or future is not None) and (
        stock is None or stock_nav is not None
    ) else None
    stock_exposure = sum(r["market_value_rmb"] or 0 for r in rows if not is_future(r))
    net = sum((r["market_value_rmb"] or 0) * (-1 if r["direction"] == "SHORT" else 1) for r in rows)
    complete = all(r["market_value_rmb"] is not None for r in rows)
    margin = sum(r.get("margin_used_rmb") or 0 for r in rows)
    margin_risk = pct(margin, future_nav)
    single, name, sector, industry, ivol, _ = concentration(rows, total, p.factors)
    if (single or 0) >= SINGLE_DANGER_LIMIT or (margin_risk or 0) >= 80:
        risk, headline = "danger", "集中度或保证金压力偏高"
    elif total is None or not complete or (single or 0) >= SINGLE_LIMIT or (sector or 0) >= INDUSTRY_LIMIT or (
        margin_risk or 0
    ) >= 60 or any(r["action_advice"] == "ROLLOVER" for r in rows):
        risk, headline = "caution", "关注估值覆盖、集中度及换月"
    else:
        risk, headline = "healthy", "当前指标未触发风控提醒"
    if stock is None and future is None:
        headline = "录入持仓后查看账户风控"
    overlap = (sum(min(pct(r["market_value_rmb"], total), pct(p.model[r["symbol"]][1], p.model_nav))
                   for r in rows if not is_future(r) and r["symbol"] in p.model and r["market_value_rmb"] is not None)
               if total and p.model_nav and scope != "cn_future" else None)
    return dict(total_equity_rmb=total, stock_equity_rmb=stock_nav, futures_equity_rmb=future_nav,
                stock_cash_rmb=stock["cash_cents"] / 100 if stock is not None else None,
                futures_available_rmb=future["available_cents"] / 100 if future is not None else 0,
                futures_margin_used_rmb=round(margin, 2), futures_risk_ratio_pct=margin_risk,
                stock_exposure_pct=pct(stock_exposure, stock_nav), net_exposure_pct=pct(net, total) if complete else None,
                portfolio_quant_score=weighted((r["quant_score"], r["market_value_rmb"]) for r in rows),
                model_overlap_pct=overlap, avg_ivol_60d_pct=ivol, max_single_weight_pct=single,
                max_single_name=name, max_industry_weight_pct=sector, max_industry_name=industry,
                risk_level=risk, risk_headline=headline)


def apply_position_weight(row, total_equity):
    value = row["market_value_rmb"]
    weight = pct(value, total_equity) if value is not None else None
    row["weight_of_total_pct"] = weight
    if (not is_future(row) and weight is not None and weight >= SINGLE_DANGER_LIMIT
            and row["model_status"] not in CORE_MODEL_STATUSES):
        row.update(action_advice="TRIM", action_label=ACTIONS["TRIM"])


def positions(settings, scope, sort_by):
    p = build_portfolio(settings, equity=scope != "cn_future")
    rows = selected(p.rows, scope)
    kpi = kpis(p, scope, rows)
    for row in rows:
        apply_position_weight(row, kpi["total_equity_rmb"])
    if sort_by == "symbol":
        rows.sort(key=lambda r: (r["symbol"], r["direction"]))
    else:
        rows.sort(key=lambda r: (r.get(sort_by) is None, -(r.get(sort_by) or 0), r["symbol"], r["direction"]))
    stock_day = p.stock_snapshot["day"] if p.stock_snapshot is not None and scope != "cn_future" else None
    future_day = p.futures_snapshot["day"] if p.futures_snapshot is not None and scope != "cn_equity" else None
    return dict(as_of=p.as_of or future_day, scope=scope, has_stock_snapshot=stock_day is not None,
                has_futures_snapshot=p.futures_snapshot is not None, snapshot_day=max(stock_day or "", future_day or "") or None,
                stock_snapshot_day=stock_day, futures_snapshot_day=future_day, kpi=kpi, items=rows)


def equity_history(settings, response, scope):
    stocks, futures, benchmark = {}, {}, {}
    if scope != "cn_future":
        if response["stock_snapshot_day"] is not None:
            stocks = {p["day"]: p["wallet_nav_rmb"] for p in wallet.summary(settings, BENCHMARK, BASE_CAPITAL)["points"]}
        with read_snapshot(settings.database) as db:
            benchmark = {r["day"]: r["nav_cents"] / 100 for r in db.execute(
                "SELECT day,nav_cents FROM daily WHERE account=? AND capital=? ORDER BY day DESC LIMIT 90",
                (BENCHMARK, BASE_CAPITAL),
            )}
    if response["futures_snapshot_day"] is not None:
        with wallet.WALLET_LOCK, closing(wallet.wallet_connection(wallet.wallet_path(settings), write=False)) as db:
            futures = {day: equity / 100 for day, equity in db.execute(
                "SELECT day,equity_cents FROM futures_snapshots ORDER BY day DESC LIMIT 90")}
    if response["stock_snapshot_day"] is not None and response["futures_snapshot_day"] is not None:
        # A combined observation requires both accounts to be recorded on the same day.
        personal = {day: stocks[day] + futures[day] for day in stocks.keys() & futures.keys() if stocks[day] is not None}
    else:
        personal = stocks or futures
    days = sorted(personal.keys() | benchmark.keys())[-90:]
    return [dict(day=day, personal_equity_rmb=personal.get(day), shadow_equity_rmb=benchmark.get(day)) for day in days]


def overview(settings, scope):
    response = positions(settings, scope, "market_value_rmb")
    kpi, rows = response["kpi"], response["items"]
    plan_count = sum(r["status"] in ("pending", "checked") for r in list_trade_plans(settings, scope))
    sessions, shadow = [], {}
    if scope != "cn_future":
        with read_snapshot(settings.database) as db:
            shadow = risk_snapshot(db)
            entry = db.execute("SELECT parts FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
        calendar = loads(entry["parts"])["calendar"]["sessions"] if entry else []
        now = datetime.now(CN)
        clock = now.time()
        opened = now.date().isoformat() in calendar and (time(9, 30) <= clock < time(11, 30)
                                                        or time(13) <= clock < time(15))
        sessions.append(dict(asset_class="cn_equity", label="A 股·ETF", state="open" if opened else "closed",
                             as_of_day=shadow["latest_session"], provenance_summary=shadow["latest_provenance_mode"] or "暂无入账"))
    mode = ManualFuturesProvider(response["has_futures_snapshot"]).mode
    if scope != "cn_equity":
        sessions.append(dict(asset_class="cn_future", label="国内期货", state="unconfigured",
                             as_of_day=response["futures_snapshot_day"],
                             provenance_summary="手工参考价 · 时段未核验" if mode == "manual_reference" else "期货行情源未配置"))
    alerts = []
    if kpi["risk_level"] != "healthy":
        alerts.append(dict(level="danger" if kpi["risk_level"] == "danger" else "warning", code="PORTFOLIO_RISK",
                           title=kpi["risk_headline"], detail="查看持仓估值与风险分布。", action_route="/positions"))
    rollover = [r["symbol"] for r in rows if r["action_advice"] == "ROLLOVER"]
    if rollover:
        alerts.insert(0, dict(level="warning", code="ROLLOVER", title="期货合约临近到期",
                              detail="、".join(sorted(set(rollover))), action_route="/positions"))
    if plan_count:
        alerts.append(dict(level="info", code="PENDING_PLANS", title=f"{plan_count} 笔交易计划待处理",
                           detail="核对计划或记录已成交价格。", action_route="/plans"))
    m200 = shadow.get("m200") or {}
    vol = shadow.get("vol_monitor") or {}
    state = m200.get("state") if scope != "cn_future" else None
    return dict(as_of=response["as_of"], scope=scope, sessions=sessions, kpi=kpi, pending_plans_count=plan_count,
                next_signal_dates=shadow["next_signals"] if scope != "cn_future" else {}, futures_adapter_mode=mode,
                equity_history=equity_history(settings, response, scope),
                market_regime=dict(m200_state=state, m200_deviation_pct=m200.get("deviation_pct") if state else None,
                                   etf_attack_cap_pct=vol.get("effective_attack_cap_pct") if state else None,
                                   summary_text={"strong": "沪深 300 周信号偏强", "weak": "沪深 300 周信号偏弱"}.get(
                                       state, "暂无适用的股票市场状态")), top_alerts=alerts)


def find_position(p, symbol, direction):
    for row in p.rows:
        if row["symbol"] == symbol.upper() and row["direction"] == direction:
            return row
    raise HTTPException(404, "wallet position not found")


def invalidation(dimensions):
    rules = {"valuation": "盈利转负或最新 PIT 估值缺失时，低估比较失效。",
             "dividend": "分红下修导致股息优势消失时，复核股息假设。",
             "ivol": "60 日特质波动率分位持续转弱时，复核风险预算。",
             "trend": "前复权收盘跌破 MA60 且趋势转弱时，复核持仓。",
             "liquidity": "停牌或成交额显著下降时，重新评估执行。"}
    available = [rules[r["key"]] for r in dimensions if r["score"] is not None]
    return available or ["待可用的 PIT 数据补齐后复核。"]


def position_analysis(settings, symbol, direction):
    future = not symbol[:6].isdigit()
    p = build_portfolio(settings, equity=not future)
    row = find_position(p, symbol, direction)
    kpi = kpis(p, "cn_future" if future else "all", p.rows)
    apply_position_weight(row, kpi["total_equity_rmb"])
    alternatives = []
    overheat_hint = None
    if future:
        dimensions = p.futures_dimensions[(row["symbol"], direction)]
        rules = ["保证金率或参考价变化后重新核对可用资金。", "距到期 15 天以内复核平仓与移仓安排。"]
    else:
        dimensions = p.factors.dimensions(row["symbol"])
        overheat_hint = position_overheat_hint(p.factors.view, row["symbol"], row["price_as_of"])
        rules = invalidation(dimensions)
        candidates = (code for code in p.factors.pool if code != row["symbol"] and p.factors.scores[code] is not None
                      and p.factors.view.opened[p.factors.index, p.factors.view.cols[code]])
        held = {r["symbol"] for r in p.rows}
        order = sorted(candidates, key=lambda code: (code in held, -p.factors.scores[code], code))
        for code in order[:3]:
            score = p.factors.scores[code]
            name, sector = p.factors.view.names[code]
            delta = score - row["quant_score"] if row["quant_score"] is not None else None
            factors = p.factors.dimensions(code)
            strongest = max(factors, key=lambda r: r["score"] if r["score"] is not None else -1)
            alternatives.append(dict(symbol=code, name=name, industry_or_sector=sector, quant_score=score,
                                     score_delta=delta, key_reason=f"{strongest['label']} {strongest['score']:.0f} 分",
                                     dimensions=factors))
    action = row["action_advice"]
    return dict(as_of=p.as_of or (p.futures_snapshot["day"] if future else None), position=row,
                verdict_headline=f"{row['name']} · {row['action_label']}",
                verdict_level={"HOLD": "positive", "TRIM": "warning", "REPLACE": "warning",
                               "ROLLOVER": "warning"}.get(action, "neutral"),
                dimensions=dimensions, invalidation_rules=rules, alternatives=alternatives,
                overheat_lock_hint=overheat_hint,
                extremes_radar=equity_extremes_hint(p.factors.view, row["symbol"], overheat_hint)
                if overheat_hint is not None else None)


def simulate_what_if(settings, payload):
    future = not payload.symbol[:6].isdigit()
    p = build_portfolio(settings, equity=not future)
    row = find_position(p, payload.symbol, payload.direction)
    scope = "cn_future" if future else "all"
    kpi = kpis(p, scope, p.rows)
    equity = kpi["total_equity_rmb"]
    price = row["last_price"]
    if price is None or (payload.target_weight_pct is not None and (equity is None or equity <= 0)):
        raise HTTPException(409, "priced position and complete equity are required for weight simulation")
    multiplier = row.get("multiplier", 1)
    unit = Decimal(str(price)) * Decimal(str(multiplier))
    lot = 1 if future else 100
    amount = payload.target_quantity
    if amount is None:
        amount = Decimal(str(equity)) * Decimal(str(payload.target_weight_pct)) / 100 / unit
    quantity = int(amount // lot) * lot
    delta = quantity - row["quantity"]
    unit_cash = unit * Decimal(str(row.get("margin_rate_pct", 100))) / 100
    before_single, _, before_sector, _, before_ivol, before_sectors = concentration(p.rows, equity, p.factors)
    adjusted = [r for r in p.rows if r is not row]
    new_value = cents(quantity * unit) / 100
    if quantity:
        adjusted.append(dict(row, market_value_rmb=new_value))
    after_single, _, after_sector, _, after_ivol, after_sectors = concentration(adjusted, equity, p.factors)
    action = (("OPEN_" if delta > 0 else "CLOSE_") + row["direction"] if future else "BUY" if delta > 0 else "SELL")
    executable = bool(delta) and delta % lot == 0 and abs(delta) <= (100_000 if future else 100_000_000)
    return dict(symbol=row["symbol"], direction=row["direction"], current_quantity=row["quantity"],
                suggested_quantity=quantity, delta_quantity=delta, estimated_cash_release_rmb=cents(-delta * unit_cash) / 100,
                before_position_weight_pct=pct(row["market_value_rmb"], equity), after_position_weight_pct=pct(new_value, equity),
                before_position_industry_weight_pct=pct(before_sectors.get(row["industry_or_sector"], 0), equity),
                after_position_industry_weight_pct=pct(after_sectors.get(row["industry_or_sector"], 0), equity),
                before_max_single_weight_pct=before_single, after_max_single_weight_pct=after_single,
                before_max_industry_weight_pct=before_sector, after_max_industry_weight_pct=after_sector,
                before_avg_ivol_pct=before_ivol, after_avg_ivol_pct=after_ivol,
                suggested_plan_side=action if executable else None, suggested_plan_quantity=abs(delta) if executable else 0)


def extremes_scan(settings):
    view = market_view(settings)
    path = wallet.wallet_path(settings)
    held = set()
    if path.is_file():
        with wallet.WALLET_LOCK, read_snapshot(path) as db:
            snapshot = wallet.snapshot_at(db, "snapshots")
            if snapshot is not None:
                held = {row[0] for row in db.execute("SELECT code FROM positions WHERE day=? AND shares>0", (snapshot[0],))}
    _, _, e4m = benchmark_holdings(settings, BENCHMARK, BASE_CAPITAL, view.as_of)
    return pool_extremes_scan(view, held, e4m)


def recommendations(settings, scope):
    p = build_portfolio(settings, equity=scope != "cn_future")
    has_wallet = p.stock_snapshot is not None or p.futures_snapshot is not None
    nav = kpis(p, "all", p.rows)["total_equity_rmb"] if scope != "cn_future" else (
        p.futures_snapshot["equity_cents"] / 100 if p.futures_snapshot is not None else None)
    equity = nav if has_wallet else BASE_CAPITAL
    result = dict(as_of=p.as_of or (p.futures_snapshot["day"] if p.futures_snapshot is not None else None),
                  scope=scope, using_real_wallet=has_wallet, reference_equity_rmb=equity, items=[])
    if scope == "cn_future":
        return result
    factors = p.factors
    view, i = factors.view, factors.index
    stocks = [r for r in p.rows if not is_future(r)]
    held = {r["symbol"]: r for r in stocks}
    ranked = sorted((code for code in factors.pool if factors.scores[code] is not None and view.opened[i, view.cols[code]]),
                    key=lambda code: (-factors.scores[code], code))
    ranks = {code: rank for rank, code in enumerate(ranked, 1)}
    _, _, _, _, _, sectors = concentration(stocks, equity, factors)
    cash = p.stock_snapshot["cash_cents"] / 100 if p.stock_snapshot is not None else (0 if has_wallet else BASE_CAPITAL)
    pool = dict.fromkeys([*p.model, *held, *ranked[:12]])
    for code in pool:
        score = factors.scores.get(code)
        if score is None:
            continue
        name, sector = view.names[code]
        asset = "cn_etf" if code in view.fund_cols else "cn_equity"
        target = pct(p.model[code][1], p.model_nav) if code in p.model else 10.0
        is_held = code in held
        buffered = factors.ranks.get(code, (999,))[0] <= 5
        group = ("HOLD_STRONG" if is_held and (code in p.model or buffered) else "BUY_CORE" if code in p.model
                 else "EXIT_ALERT" if is_held and score < 35 else "WATCHLIST")
        if group == "EXIT_ALERT":
            target = 0.0
        price, price_day = view.price(code, i)
        per_lot = Decimal(str(price)) * 100 if price else None
        desired = int((Decimal(str(equity)) * Decimal(str(target)) / 100) // per_lot) * 100 if equity and per_lot else 0
        current = held[code]["quantity"] if is_held else 0
        quantity = ((current // 100) * 100 if group == "EXIT_ALERT" else max(0, (desired - current) // 100) * 100)
        if equity is None or per_lot is None:
            quantity = 0
        amount = cents(Decimal(str(price)) * quantity) / 100 if price else 0
        after = pct(sectors.get(sector, 0) + (-amount if group == "EXIT_ALERT" else amount), equity)
        warning = f"试算后{sector}占总权益 {after:.1f}%" if after is not None and after >= INDUSTRY_LIMIT else None
        dimensions = factors.dimensions(code)
        explanations = {"BUY_CORE": "进入 E4M 最新持仓，属于核心候选。", "HOLD_STRONG": "当前持有，仍在模型持仓或缓冲区。",
                        "WATCHLIST": "进入观察范围，等待模型信号确认。", "EXIT_ALERT": "综合分偏低，且已离开模型持仓和缓冲区。"}
        strengths = sorted((r for r in dimensions if r["score"] is not None), key=lambda r: -r["score"])
        reasons = [explanations[group]]
        for factor in strengths[:2]:
            score_display = Decimal(str(factor["score"])).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            reasons.append(f"{factor['label']}：{factor['raw_display']}，得分 {score_display}。")
        while len(reasons) < 3:
            reasons.append("其他维度暂缺可用截面，等待补齐。")
        raw, opened, column = view.series(code)
        prev = number(raw["pre_close"][i, column])
        change = (price / prev - 1) * 100 if price and prev and opened[i] else None
        result["items"].append(dict(
            symbol=code, name=name, asset_class=asset, industry_or_sector=sector or "未分类", group=group,
            quant_score=score, rank=ranks.get(code), rank_total=len(ranks), in_buffer=buffered, already_held=is_held,
            last_price=price, change_pct=change, reasons=reasons, dimensions=dimensions, invalidation_rules=invalidation(dimensions),
            risk_notes=[warning] if warning else [], strategy_tags=[BENCHMARK] if code in p.model else [],
            extremes_radar=equity_extremes_hint(view, code, position_overheat_hint(view, code, price_day)),
            sizing=dict(based_on_equity_rmb=equity, using_real_wallet=has_wallet, target_weight_pct=target,
                        suggested_quantity=quantity, estimated_amount_rmb=amount, cash_sufficient=group == "EXIT_ALERT" or cash >= amount,
                        post_trade_industry_weight_pct=after, concentration_warning=warning),
        ))
    result["items"].sort(key=lambda r: (-r["quant_score"], r["symbol"]))
    return result
