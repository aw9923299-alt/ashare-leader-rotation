"""Run the Phase 24 CTA study from a local futures lake and admitted NAVs."""

import argparse
from collections import defaultdict
from dataclasses import replace
import csv
from datetime import date
import json
from math import isfinite
from pathlib import Path
import sys

import numpy as np
from duckdb import Error as DuckDBError

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.cn_futures.cta_backtest import (BUCKET, CAMPAIGNS, CAPITALS, CARRY_SCALE, DECOMPOSITION,
                                             TARGET_VOLS, Quote, Signal, carry_score, has_opening_limits,
                                             replay, trend_score)
from research.cn_futures.listing import (load_opening_limit_evidence, snapshot_gap_keys,
                                        validate_listing_days, validate_snapshot_gaps)
from research.cn_futures.products import MACRO_CTA_BUCKETS, VOL_SESSIONS
from research.lake.catalog import connect, literal
from research.lake.cn_futures import register_futures
from research.lake.offline import digest, dump
from research.lake.phase21_storage import register_phase20
from research.lake.schemas import lake_root
from research.v2.signed_baselines import rebuild_signed_baselines

ROOT = Path(__file__).resolve().parents[1]
LISTING_POLICY = ROOT / "data/verified/phase24_first_listings.json"
OPENING_SNAPSHOT_GAPS = ROOT / "reports/phase24_futures_cta/phase24_followup_coverage_gaps.csv"
START, IS_END, OOS_START = map(date.fromisoformat, ("2016-01-04", "2023-01-20", "2023-01-21"))
BEAR = (date(2021, 3, 1), date(2023, 11, 19))
DRAWS, BLOCK = 200, 20
PROTOCOL = {
    "start": START.isoformat(), "is_end": IS_END.isoformat(), "oos_start": OOS_START.isoformat(),
    "rule": "IS Calmar at RMB 2m, then net return, then predefined candidate order",
    "candidates": [[signal, vol] for signal in CAMPAIGNS for vol in TARGET_VOLS],
    "volatility_sessions": VOL_SESSIONS, "carry_score_scale": CARRY_SCALE,
    "decomposition": [
        dict(cell=cell, direction=direction, sizing=sizing)
        for cell, (direction, sizing) in DECOMPOSITION.items()
    ],
    "decomposition_budget": "100% gross fixed notional or the IS-locked volatility target, before common caps",
    "contracts": list(BUCKET), "capitals": list(CAPITALS), "draws": DRAWS, "block_sessions": BLOCK,
    "limit_guard": "official_prices_required",
    "known_limit_gap_rule": "verified_or_quarantined_before_matching",
    "listing_day_rule": "verified_first_listing_no_signal_no_orders",
    "verdict": {"positive_oos_cta_both_capitals": True, "both_oos_drawdowns_improve": True, "p_upper_max": .05},
}


def load_segment(db, begin, end, limit_file):
    products = tuple(BUCKET)
    where = "trade_date BETWEEN ? AND ? AND underlying IN (" + ",".join("?" for _ in products) + ")"
    parameters = [begin, end, *products]
    panel = defaultdict(dict)
    for d, product, contract, settle, lot, r20, r60, v20, v60, carry, destock, roll in db.execute(f"""
        SELECT trade_date, underlying, dominant_contract, settle, multiplier, ret_20d, ret_60d,
               vol_20d, vol_60d, carry_ann, destock_20d, is_roll_day
        FROM v_cn_futures_cta_panel WHERE {where} ORDER BY trade_date, underlying
    """, parameters).fetchall():
        if product in panel[d]:
            raise ValueError(f"Duplicate futures signal: {d} {product}")
        panel[d][product] = Signal(contract, settle, lot, r20, r60, v20, v60, carry, destock, roll)
    relation = (f"read_parquet({literal(limit_file.as_posix())})" if limit_file else
                "(SELECT NULL::DATE AS trade_date, NULL::VARCHAR AS contract_code, "
                "NULL::DOUBLE AS up_limit, NULL::DOUBLE AS down_limit WHERE false)")
    if limit_file and db.execute(f"""
        SELECT count(*) FROM (
            SELECT trade_date,contract_code FROM {relation}
            WHERE trade_date BETWEEN ? AND ?
            GROUP BY trade_date,contract_code
            HAVING count(*)<>1 OR NOT coalesce(bool_and(
                isfinite(up_limit) AND isfinite(down_limit) AND up_limit>down_limit AND down_limit>0
            ), false))
    """, [begin, end]).fetchone()[0]:
        raise ValueError("Invalid or duplicate opening-limit evidence")
    tape = defaultdict(dict)
    for d, code, opened, settle, lot, expiry, up, down in db.execute(f"""
        SELECT b.trade_date,b.contract_code,b.open,b.settle,b.multiplier,c.delist_date,l.up_limit,l.down_limit
        FROM (SELECT * FROM v_cn_futures_daily_bars WHERE {where}) b
        JOIN v_cn_futures_contracts c USING (contract_code)
        LEFT JOIN {relation} l ON (b.trade_date,b.contract_code)=(l.trade_date,l.contract_code)
    """, parameters).fetchall():
        if code in tape[d]:
            raise ValueError(f"Duplicate futures quote: {d} {code}")
        tape[d][code] = Quote(opened, settle, lot, expiry, up, down)
    return panel, tape


def validate_coverage(calendar, panel, tape, listed, begin, end, window, *, listing_days=None,
                      quarantined=frozenset()):
    days = sorted(day for day in calendar if begin <= day <= end)
    if not days:
        raise ValueError(f"{window} coverage failed: no expected exchange sessions")
    errors, coverage = [], {}
    listing_days = {} if listing_days is None else listing_days
    for product in BUCKET:
        first_listed = listed.get(product)
        if first_listed is None:
            errors.append(f"{product} missing listing metadata")
            continue
        eligible = [day for day in days if day >= first_listed]
        missing, invalid_limits, quarantined_limits = [], [], 0
        for day in eligible:
            if day == first_listed and product in listing_days:
                continue
            signal = panel.get(day, {}).get(product)
            quote = tape.get(day, {}).get(signal.contract) if signal else None
            if (signal is None or quote is None or quote.expiry is None or quote.expiry < day
                    or any(value is None or not isfinite(value) or value <= 0
                           for value in (signal.settle, signal.multiplier, quote.settle, quote.multiplier))):
                missing.append(day)
            elif (day, signal.contract) in quarantined:
                quarantined_limits += 1
            elif (not has_opening_limits(quote) or
                  quote.open is not None and not quote.down_limit <= quote.open <= quote.up_limit):
                invalid_limits.append(day)
        coverage[product] = dict(expected_sessions=len(eligible), missing_signal=len(missing),
                                 invalid_limits=len(invalid_limits), quarantined_limits=quarantined_limits,
                                 listed=first_listed.isoformat())
        if product in listing_days:
            coverage[product]["listing_no_signal"] = listing_days[product]
        if missing or invalid_limits:
            first_missing = min(missing + invalid_limits)
            errors.append(f"{product} missing_signal={len(missing)} invalid_limits={len(invalid_limits)}"
                          f" expected={len(eligible)} first_gap={first_missing}")
    if errors:
        raise ValueError(f"{window} coverage failed: " + "; ".join(errors))
    return coverage


def metrics(days, returns):
    if not days:
        return dict(sessions=0, first=None, last=None, net=None, annual_return=None, max_drawdown=None, calmar=None,
                    annual_volatility=None)
    values = np.asarray(returns, dtype=float)
    nav = np.r_[1., np.cumprod(1. + values)]
    drawdown = float(np.min(nav / np.maximum.accumulate(nav) - 1))
    years = max(1, (days[-1] - days[0]).days + 1) / 365.25
    annual = float(nav[-1] ** (1 / years) - 1)
    return dict(sessions=len(days), first=days[0].isoformat(), last=days[-1].isoformat(), net=float(nav[-1] - 1),
                annual_return=annual, max_drawdown=drawdown, calmar=annual / abs(drawdown) if drawdown < 0 else None,
                annual_volatility=float(values.std(ddof=1) * np.sqrt(VOL_SESSIONS)) if len(values) > 1 else None)


def daily_returns(book):
    previous = book.capital
    result = {}
    for row in book.daily:
        result[row["day"]] = row["equity"] / previous - 1
        previous = row["equity"]
    return result


def summarize(series, begin, end):
    days = [d for d in sorted(series) if begin <= d <= end]
    return metrics(days, [series[d] for d in days])


def lock_candidates(days, panel, tape, weekly, *, listing_days=None):
    prefix = [d for d in days if d <= IS_END]
    if not prefix or prefix[-1] != IS_END:
        raise ValueError("The lake does not cover the complete IS window")
    rows = []
    for model, target in PROTOCOL["candidates"]:
        try:
            book = replay(prefix, panel, tape, weekly, start=START, campaign=model, target_vol=target,
                          capital=CAPITALS[0], listing_days=listing_days)
        except ValueError as exc:
            rows.append(dict(model=model, target_vol=target, status="ineligible", reason=str(exc)))
            continue
        status = "ok" if book.fills and not book.missing_limit_orders else "ineligible"
        rows.append(dict(model=model, target_vol=target, status=status, fills=len(book.fills),
                         missing_limit_orders=book.missing_limit_orders,
                         **summarize(daily_returns(book), START, IS_END)))
    eligible = [row for row in rows if row["status"] == "ok"]
    if not eligible:
        raise ValueError("There are no executable candidates with complete opening-limit evidence in IS")
    winner = max(eligible, key=lambda row: (row["calmar"] if row["calmar"] is not None else
                                           float("inf") if row["net"] > 0 else float("-inf"), row["net"]))
    return dict(protocol=PROTOCOL, winner={k: winner[k] for k in ("model", "target_vol")}, candidates=rows)


def read_benchmarks(end, signed_export=None, expected_sha=None):
    if signed_export is not None:
        if expected_sha is None or digest(signed_export) != expected_sha.lower():
            raise ValueError("Signed benchmark NAV export digest differs")
        books = {"E4M": {}, "THREE_PILLAR_60_40": {}}
        with signed_export.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                day = date.fromisoformat(row["trade_date"])
                if day > end:
                    continue
                for name, nav in books.items():
                    if value := row[name].strip():
                        number = float(value)
                        if not isfinite(number) or number <= 0 or day in nav:
                            raise ValueError("Invalid or duplicate signed benchmark NAV")
                        nav[day] = number
        return {CAPITALS[1]: books}
    days, rebuilt = rebuild_signed_baselines(ROOT)
    result = {capital: {} for capital in CAPITALS}
    for (name, capital), book in rebuilt.items():
        if capital in result:
            result[capital][name] = {date.fromisoformat(d): int(nav) for d, nav in
                                     zip(days[book["first"]:book["end"]], book["nav"], strict=True)
                                     if d <= end.isoformat()}
    return result


def rebalance(days, core, cta, core_weight):
    weights = np.asarray([core_weight, 1-core_weight])
    balance = weights.copy()
    merged = []
    for i, day in enumerate(days):
        opening = balance.sum()
        if i and days[i-1].year != day.year:
            turnover = np.abs(weights * opening - balance).sum()
            balance = weights * (opening - turnover * .001)
        balance *= 1 + np.asarray([core[i], cta[i]])
        merged.append(float(balance.sum() / opening - 1))
    return np.asarray(merged)


def paired_test(core, mixed, seed=24020):
    if len(core) < 5 * BLOCK:
        return dict(p_upper=None, draws=0, block_sessions=BLOCK)
    delta = np.log1p(mixed) - np.log1p(core)
    block_sums = np.add.reduceat(delta, np.arange(0, len(delta), BLOCK))
    null = np.random.default_rng(seed).choice((-1, 1), size=(DRAWS, len(block_sums))) @ block_sums
    return dict(p_upper=float((1 + np.count_nonzero(null >= delta.sum() - 1e-12)) / (DRAWS + 1)),
                draws=DRAWS, block_sessions=BLOCK, blocks=len(block_sums), paired_log_return=float(delta.sum()))


def compare(core_nav, cta_nav, weight, begin, end):
    common = sorted(core_nav.keys() & cta_nav.keys())
    days, core, cta = [], [], []
    for previous, day in zip(common, common[1:]):
        if begin <= day <= end:
            days.append(day)
            core.append(core_nav[day] / core_nav[previous] - 1)
            cta.append(cta_nav[day] / cta_nav[previous] - 1)
    core, cta = np.asarray(core), np.asarray(cta)
    mixed = rebalance(days, core, cta, weight)
    corr = float(np.corrcoef(core, cta)[0, 1]) if len(days) > 1 and np.std(core) > 0 and np.std(cta) > 0 else None
    return dict(correlation=corr, core=metrics(days, core), blended=metrics(days, mixed),
                **(paired_test(core, mixed) if begin == OOS_START else {}))


def review(books, benchmarks, end, *, quarantined=()):
    spans = {"W1": (START, end), "IS": (START, IS_END), "OOS": (OOS_START, end), "W_Bear": BEAR}
    book_summary = {}
    for capital, book in books.items():
        outcomes = daily_returns(book)
        attribution = defaultdict(float, dict.fromkeys(set(BUCKET.values()), 0.))
        for row in book.daily:
            for bucket, value in row["bucket_pnl"].items():
                attribution[bucket] += value
        book_summary[str(capital)] = dict(
            windows={name: summarize(outcomes, *span) for name, span in spans.items()},
            years={str(year): summarize(outcomes, date(year, 1, 1), date(year, 12, 31))
                   for year in sorted({d.year for d in outcomes})},
            bucket_pnl_rmb=dict(sorted(attribution.items())), fills=len(book.fills),
            friction_rmb=sum(fill.fee + fill.slippage for fill in book.fills),
            peak_margin=max((row["margin"] / row["equity"] for row in book.daily), default=0.),
            blocked_orders=book.blocked_orders, missing_limit_orders=book.missing_limit_orders,
            official_lock_orders=book.official_lock_orders, unavailable_open_orders=book.unavailable_open_orders,
            slippage_limit_orders=book.slippage_limit_orders)
    mixes_by_capital = {}
    for capital, baselines in benchmarks.items():
        cta_nav = {row["day"]: row["equity"] for row in books[capital].daily}
        mixes_by_capital[str(capital)] = {
            name: {window: compare(baselines[name], cta_nav, weight, *span) for window, span in spans.items()}
            for name, weight in (("E4M", .8), ("THREE_PILLAR_60_40", .75))}
    primary = max(benchmarks)
    mixes = mixes_by_capital[str(primary)]
    for mixed in mixes.values():
        oos = mixed["OOS"]
        oos["drawdown_improved"] = (oos["blended"]["max_drawdown"] is not None
                                     and oos["blended"]["max_drawdown"] > oos["core"]["max_drawdown"])
    sums = [item["windows"]["OOS"] for item in book_summary.values()]
    gates = dict(
        both_cta_positive=all(summary["net"] is not None and summary["net"] > 0 for summary in sums),
        both_drawdowns_improve=all(mix["OOS"]["drawdown_improved"] for mix in mixes.values()),
        both_p_at_most_005=all(mix["OOS"]["p_upper"] is not None and mix["OOS"]["p_upper"] <= .05 for mix in mixes.values()),
        opening_limit_evidence=not quarantined and all(not book.missing_limit_orders for book in books.values()))
    return dict(verdict="PASS_CTA_OBSERVER_CANDIDATE" if all(gates.values()) else "ARCHIVE_ONLY",
                gates=gates, books=book_summary, mixes=mixes, mixes_by_capital=mixes_by_capital,
                verdict_benchmark_capital=primary,
                limit_guard_mode="official_prices_required",
                missing_limit_orders=sum(b.missing_limit_orders for b in books.values()),
                official_lock_orders=sum(b.official_lock_orders for b in books.values()),
                slippage_limit_orders=sum(b.slippage_limit_orders for b in books.values()),
                unavailable_open_orders=sum(b.unavailable_open_orders for b in books.values()),
                macro17={name: list(products) for name, products in MACRO_CTA_BUCKETS.items()})


def contribution_decomposition(days, panel, tape, weekly, end, target_vol, *, listing_days=None):
    spans = {"W1": (START, end), "IS": (START, IS_END), "OOS": (OOS_START, end), "W_Bear": BEAR}
    result = {}
    for capital in CAPITALS:
        cells = {}
        for model in DECOMPOSITION:
            try:
                book = replay(days, panel, tape, weekly, start=START, campaign=model,
                              target_vol=target_vol, capital=capital, listing_days=listing_days)
            except ValueError as exc:
                cells[model] = dict(status="ineligible", reason=str(exc))
                continue
            status = "ok" if book.fills and not book.missing_limit_orders else "ineligible"
            returns = daily_returns(book)
            cells[model] = dict(status=status, fills=len(book.fills), missing_limit_orders=book.missing_limit_orders,
                                friction_rmb=sum(fill.fee + fill.slippage for fill in book.fills),
                                windows={window: summarize(returns, *span) for window, span in spans.items()})
        effects = {}
        if all(cell["status"] == "ok" for cell in cells.values()):
            for window in spans:
                rows = [cells[model]["windows"][window] for model in DECOMPOSITION]
                comparisons = {}
                for metric in ("net", "calmar"):
                    if any(row[metric] is None for row in rows):
                        continue
                    long_fixed, long_scaled, trend_fixed, trend_scaled = (row[metric] for row in rows)
                    comparisons[metric] = dict(
                        direction_fixed=trend_fixed - long_fixed, direction_scaled=trend_scaled - long_scaled,
                        sizing_long=long_scaled - long_fixed, sizing_trend=trend_scaled - trend_fixed,
                        interaction=(trend_scaled - trend_fixed) - (long_scaled - long_fixed))
                effects[window] = comparisons
        result[str(capital)] = dict(cells=cells, effects=effects)
    return result


def score_distribution(panel, end):
    values = {"tsmom": [], "carry": []}
    for day, products in panel.items():
        if not START <= day <= end:
            continue
        for signal in products.values():
            trend = trend_score(signal)
            if trend is None:
                continue
            values["tsmom"].append(trend)
            carry = carry_score(signal.carry)
            if carry is not None:
                values["carry"].append(carry)
    result = {}
    for name, scores in values.items():
        distribution = {"observations": len(scores)}
        if scores:
            distribution.update(zip(("p10", "p50", "p90"), map(float, np.quantile(scores, (.1, .5, .9))), strict=True))
        result[name] = distribution
    return result


def report_text(result, lock):
    slip_note = (f"两跳滑点报价越板 {result['slippage_limit_orders']} 笔。"
                 if "slippage_limit_orders" in result else "")
    lines = ["# Phase 24 国内商品 CTA 离线研究", "",
             f"裁决 **{result['verdict']}**。全研究过程市场请求数为 0。",
             f"IS 锁定 **{lock['winner']['model']}**，年化目标波动率 **{lock['winner']['target_vol']:.0%}**。", "",
             "按真实合约开盘成交、结算价盯市。每侧扣除 2 ticks 滑点和万分之 1.5 手续费。",
             "组合年度首个共同交易日调回目标权重，两侧各扣 10 bp。OOS 使用 200 次 20 日配对块符号置换。",
             f"缺失或无效官方板价拒单 {result['missing_limit_orders']} 笔，"
             f"开盘方向封板 {result['official_lock_orders']} 笔。{slip_note}开盘价为空时顺延。", "",
             "## 挂牌首日与盘前快照", "",
             f"已核验缺口快照 {len(result['opening_evidence']['verified_snapshots'])} 条。"
             f"隔离未核验板价 {len(result['opening_evidence']['quarantined'])} 个合约日。"
             "隔离合约日只在实际发单被拒时增加拒单计数。"
             "未核验板价进入观察员签发门槛，挂牌首日无信号、无订单。", "",
             "| 分段 | 品种 | 挂牌首日 | 合约数 | 未核验板价 | 下一交易会话主力 |",
             "| --- | --- | --- | ---: | ---: | --- |"]
    for window, products in result["coverage"].items():
        for product, row in products.items():
            if listing := row.get("listing_no_signal"):
                lines.append(f"| {window} | {product} | {listing['date']} | {len(listing['contracts'])} | "
                             f"{len(listing['unverified_opening_limits'])} | {listing['next_dominant'] or '—'} |")
    lines += ["", "## macro17 商品池", "",
             *(f"- {name}：{'、'.join(products)}" for name, products in result["macro17"].items()),
             "", "第 17 个商品 P 为棕榈油，补足农产品桶的油脂敞口。",
             "", "| 资金 | 窗口 | 首日 | 末日 | 会话 | 净收益 | 年化 | 最大回撤 | Calmar |",
             "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    def percent(value):
        return f"{value:.2%}" if value is not None else "—"
    def number(value):
        return f"{value:.4f}" if value is not None else "—"
    for capital, book in result["books"].items():
        for span, row in (book["windows"] | book["years"]).items():
            lines.append(f"| {capital} | {span} | {row['first'] or '—'} | {row['last'] or '—'} | {row['sessions']} | "
                         f"{percent(row['net'])} | {percent(row['annual_return'])} | "
                         f"{percent(row['max_drawdown'])} | {number(row['calmar'])} |")
    lines += ["", "## 信号量纲与典型分布", "",
              "面板波动率为日收益样本标准差乘 √242。TSMOM 将 20/60 日累计收益分别除以"
              " `Vol_ann × √(horizon / 242)`，各截在 [-2, 2] 后等权。旧分母多乘 √242，约 15.56 倍。",
              "Carry 为近远月结算价比差按到期日差折年化，再除以 0.15 并截在 [-2, 2]。"
              "两项均无量纲，C2 分别赋予 65% 和 35% 权重。", "",
              "| 分量 | 有效品种日 | P10 | P50 | P90 |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for name, distribution in result["score_distribution"].items():
        quantiles = [number(distribution.get(key)) for key in ("p10", "p50", "p90")]
        lines.append(f"| {name} | {distribution['observations']} | {' | '.join(quantiles)} |")
    lines += ["", "## Kim–Tse–Wald 2×2 趋势方向与波动率缩放", "",
              "四组共用合约、周频信号、整手、摩擦和风险上限。方向取恒定多头或 TSMOM 正负号，"
              "固定名义组在风险上限前将账户权益等分为各品种名义头寸，缩放组按 IS 落锁目标等分风险。",
              "[Kim、Tse 和 Wald 原文](https://doi.org/10.1016/j.finmar.2016.05.003)", "",
              "| 资金 | 对照 | 窗口 | 状态 | 会话 | 净收益 | 最大回撤 | 年化波动率 | Calmar |",
              "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for capital, comparison in result["decomposition_2x2"].items():
        for name, cell in comparison["cells"].items():
            if "windows" not in cell:
                lines.append(f"| {capital} | {name} | — | {cell['reason']} | — | — | — | — | — |")
            for span, row in cell.get("windows", {}).items():
                lines.append(f"| {capital} | {name} | {span} | {cell['status']} | {row['sessions']} | "
                             f"{percent(row['net'])} | {percent(row['max_drawdown'])} | "
                             f"{percent(row['annual_volatility'])} | {number(row['calmar'])} |")
    lines += ["", "| 资金 | 窗口 | 度量 | 固定名义下趋势增量 | 缩放下趋势增量 | 多头下缩放增量 | 趋势下缩放增量 | 交互差 |",
              "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for capital, comparison in result["decomposition_2x2"].items():
        for span, effects in comparison["effects"].items():
            for metric, deltas in effects.items():
                fmt = percent if metric == "net" else number
                values = [fmt(value) for value in deltas.values()]
                lines.append(f"| {capital} | {span} | {metric} | {' | '.join(values)} |")
    lines += ["", "## OOS 跨资产混编", "", "| 资金 | 核心策略 | 共同首日 | 共同末日 | 会话 | 日收益相关性 | 核心最大回撤 | 混编最大回撤 | 单侧 p |",
              "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for capital, comparison in result["mixes_by_capital"].items():
        for name, mixed in comparison.items():
            oos = mixed["OOS"]
            core, blend = oos["core"], oos["blended"]
            corr = f"{oos['correlation']:.3f}" if oos["correlation"] is not None else "—"
            pvalue = f"{oos['p_upper']:.4f}" if oos["p_upper"] is not None else "—"
            lines.append(f"| {capital} | {name} | {core['first'] or '—'} | {core['last'] or '—'} | {core['sessions']} | {corr} | {percent(core['max_drawdown'])} | {percent(blend['max_drawdown'])} | {pvalue} |")
    lines += ["", "## 分桶归因（元）", "", "| 资金 | 宏观桶 | 扣费后盯市盈亏 |", "| --- | --- | ---: |"]
    for capital, book in result["books"].items():
        for bucket, pnl in book["bucket_pnl_rmb"].items():
            lines.append(f"| {capital} | {bucket} | {pnl:,.2f} |")
    return "\n".join(lines) + "\n"


def run(args):
    require_runtime_guard()
    protected = verify_frozen_locks(ROOT)
    root = lake_root(ROOT)
    if (args.out / "phase24_verdict.json").exists():
        raise ValueError("This study output already contains a completed OOS verdict")
    limits = (args.opening_limits or root / "cn_futures/opening_limits/part.parquet").resolve()
    if not limits.is_file():
        if args.opening_limits is not None:
            raise ValueError("Specified opening-limit Parquet does not exist")
        limits = None
    with args.calendar.open(encoding="utf-8", newline="") as stream:
        calendar = {date.fromisoformat(row["date"]): row["week_end"] == "1" for row in csv.DictReader(stream)}
    if not calendar or min(calendar) > START or max(calendar) < args.end or IS_END not in calendar:
        raise ValueError(f"Exchange calendar must cover {START} through {args.end}, including {IS_END}")
    weekly = {day for day, flag in calendar.items() if flag}
    coverage_only = getattr(args, "coverage_only", False)
    coverage, failures = {}, []
    listing_policy = json.loads(LISTING_POLICY.read_bytes())
    notice_dir = root / "evidence/phase24_gate_followup"
    evidence_path = getattr(args, "opening_limit_evidence", None)
    opening_evidence = load_opening_limit_evidence(evidence_path)
    listing_days = defaultdict(set)
    quarantined = set()

    def check_coverage(db, window, days, panel, tape, listed, begin, end):
        snapshots = tuple(snapshot_gap_keys(OPENING_SNAPSHOT_GAPS, begin, end))
        first_listings = {
            (day, code) for listing in listing_policy.values()
            if begin <= (day := date.fromisoformat(listing["launch_date"])) <= end
            for code in listing["contracts"]
        }
        unavailable = (first_listings | set(snapshots)) - opening_evidence.keys()
        for day, code in unavailable:
            quote = tape.get(day, {}).get(code)
            if quote is not None:
                tape[day][code] = replace(quote, up_limit=None, down_limit=None)
        quarantined.update(unavailable)
        audited, verified = {}, []
        try:
            audited = validate_listing_days(db, sorted(calendar), panel, tape, listed, begin, end,
                                            listing_policy, notice_dir, opening_evidence, quarantined=unavailable)
        except ValueError as exc:
            failures.append(f"{window} {exc}")
        try:
            coverage[window] = validate_coverage(days, panel, tape, listed, begin, end, window,
                                                 listing_days=audited, quarantined=unavailable)
        except ValueError as exc:
            failures.append(str(exc))
        for product, receipt in audited.items():
            listing_days[date.fromisoformat(receipt["date"])].add(product)
        try:
            verified = validate_snapshot_gaps(snapshots, tape, opening_evidence, quarantined=unavailable)
        except ValueError as exc:
            failures.append(str(exc))
        if failures and not coverage_only:
            raise ValueError(" | ".join(failures))
        return verified

    with connect(":memory:") as db:
        register_phase20(db, root)
        register_futures(db, root)
        listed = dict(db.execute("""
            SELECT underlying, min(list_date) FROM v_cn_futures_contracts GROUP BY underlying
        """).fetchall())
        begin = date(2015, 12, 15)
        earlier_panel, earlier_tape = load_segment(db, begin, IS_END, limits)
        days = sorted(d for d in calendar if begin <= d <= IS_END)
        snapshots = check_coverage(db, "IS", days, earlier_panel, earlier_tape, listed, START, IS_END)
        if not coverage_only:
            lock = lock_candidates(days, earlier_panel, earlier_tape, weekly, listing_days=listing_days)
            lock_path = args.out / "phase24_is_lock.json"
            if lock_path.exists() and json.loads(lock_path.read_bytes()) != lock:
                raise ValueError("Existing IS lock differs. Use a new report directory to retain both versions.")
            if not lock_path.exists():
                dump(lock_path, lock)
        later_panel, later_tape = load_segment(db, OOS_START, args.end, limits)
        later_days = sorted(d for d in calendar if OOS_START <= d <= args.end)
        snapshots += check_coverage(db, "OOS", later_days, later_panel, later_tape, listed, OOS_START, args.end)
    if failures:
        raise ValueError(" | ".join(failures))
    unavailable = [dict(trade_date=day.isoformat(), contract=code) for day, code in sorted(quarantined)]
    if coverage_only:
        return dict(status="coverage_ok", coverage=coverage, verified_opening_snapshots=len(snapshots),
                    quarantined_opening_limits=unavailable)
    days.extend(later_days)
    panel, tape = earlier_panel | later_panel, earlier_tape | later_tape
    winner = lock["winner"]
    books = {capital: replay(days, panel, tape, weekly, start=START, capital=capital,
                             campaign=winner["model"], target_vol=winner["target_vol"],
                             listing_days=listing_days) for capital in CAPITALS}
    benchmarks = read_benchmarks(args.end, args.benchmark_nav, args.benchmark_sha256)
    review_data = review(books, benchmarks, args.end, quarantined=quarantined)
    review_data["score_distribution"] = score_distribution(panel, args.end)
    review_data["decomposition_2x2"] = contribution_decomposition(
        days, panel, tape, weekly, args.end, winner["target_vol"], listing_days=listing_days)
    review_data["benchmark_coverage"] = {
        name: dict(observations=len(nav), first=min(nav).isoformat() if nav else None,
                   last=max(nav).isoformat() if nav else None) for name, nav in benchmarks[max(benchmarks)].items()
    }
    review_data["market_http_requests"] = 0
    review_data["coverage"] = coverage
    review_data["opening_evidence"] = dict(verified_snapshots=snapshots, quarantined=unavailable,
                                           receipt_sha256=digest(evidence_path) if evidence_path else None)
    if protected != verify_frozen_locks(ROOT):
        raise ValueError("A frozen file changed during the study")
    (args.out / "phase24_report.md").write_text(report_text(review_data, lock), encoding="utf-8", newline="\n")
    dump(args.out / "phase24_verdict.json", review_data)
    return review_data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 3))
    parser.add_argument("--calendar", type=Path, default=ROOT / "data/calendar.csv")
    parser.add_argument("--coverage-only", action="store_true", help="Validate both segments without writing a lock")
    parser.add_argument("--opening-limits", type=Path,
                        help="Local Parquet with trade_date, contract_code, up_limit and down_limit known at the open")
    parser.add_argument("--opening-limit-evidence", type=Path,
                        help="Reviewed CSV receipts for first-listed contracts and the known snapshot gaps")
    parser.add_argument("--benchmark-nav", type=Path,
                        help="Signed historical CSV with trade_date, E4M and THREE_PILLAR_60_40 columns")
    parser.add_argument("--benchmark-sha256", help="Expected SHA-256 from the benchmark export sign-off")
    parser.add_argument("--out", type=Path, default=ROOT / "reports/phase24_futures_cta")
    args = parser.parse_args()
    if args.end < OOS_START:
        parser.error("The study end must enter the OOS window")
    if bool(args.benchmark_nav) != bool(args.benchmark_sha256):
        parser.error("Supply the benchmark export together with its signed SHA-256")
    default_out = ROOT / "reports/phase24_futures_cta"
    args.out = args.out.resolve()
    if "reports" in {part.casefold() for part in args.out.parts} and not args.out.is_relative_to(default_out):
        parser.error("Use the Phase 24 output directory or a path outside historical reports")
    with forbid_http() as audit:
        try:
            result = run(args)
        except (OSError, RuntimeError, ValueError, KeyError, DuckDBError) as exc:
            print(json.dumps(dict(status="failed", error_type=type(exc).__name__,
                                  reason=str(exc), **audit)))
            return 1
        if audit["market_http_requests"] != 0:
            raise RuntimeError("The Phase 24 study made an unexpected network request")
    print(json.dumps((result if args.coverage_only else dict(status="ok", verdict=result["verdict"])) | audit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
