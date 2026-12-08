"""Run the independent Micro-CTA study from local contract tape and signed NAVs."""

import argparse
from collections import defaultdict
import csv
from dataclasses import asdict, replace
from datetime import date
import gzip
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
from core.publication import writer_lock
from research.cn_futures.cta_backtest import Quote, Signal, WARMUP, has_opening_limits
from research.cn_futures.listing import load_opening_limit_evidence, snapshot_gap_keys, validate_snapshot_gaps
from research.cn_futures.micro_cta import (
    ADD, BUCKET_CAP, ENTRY, LEVERAGE_CAP, LIMIT_COUNTERS, LONG_FIXED, MARGIN_CAP, MODELS,
    RETAIN, SINGLE_LOT_CAP, TIERS, Contract, replay,
)
from research.cn_futures.products import ALL_PRODUCT_SPECS, MICRO_BUCKETS, MICRO_PRESETS, VOL_SESSIONS
from research.lake.catalog import connect, literal
from research.lake.cn_futures import register_futures, standard_code
from research.lake.offline import digest, dump
from research.lake.phase21_storage import register_phase20
from research.lake.schemas import lake_root
from scripts.run_phase24_futures_cta_study import (
    BEAR, IS_END, OOS_START, OPENING_SNAPSHOT_GAPS, START, daily_returns, metrics,
    paired_test, read_benchmarks, rebalance,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/phase24_micro_cta_10w"
WARMUP_START, END = date(2015, 12, 15), date(2026, 12, 3)
SPANS = {"W1": (START, END), "IS": (START, IS_END), "OOS": (OOS_START, END), "W_Bear": BEAR}
CANDIDATES = [(model, tier) for model in MODELS for tier in TIERS]
MIN_ACTIVE, MIN_FILLS = .30, 20
BASELINE_CAPITAL = 450_000
BENCHMARKS = ("E4M", "THREE_PILLAR_60_40")


def read_calendar(path):
    calendar = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            day = date.fromisoformat(row["date"])
            if day in calendar or day.weekday() >= 5 or row["week_end"] not in ("0", "1"):
                raise ValueError(f"Duplicate or invalid exchange session: {day}")
            calendar[day] = row["week_end"] == "1"
    sessions = sorted(calendar)
    for day, following in zip(sessions, sessions[1:]):
        if calendar[day] != (day.isocalendar()[:2] != following.isocalendar()[:2]):
            raise ValueError(f"Exchange calendar has an incorrect weekly boundary: {day}")
    for anchor in (START, IS_END, END):
        if anchor not in calendar:
            raise ValueError(f"Exchange calendar missing study boundary {anchor}")
    if min(calendar) > WARMUP_START:
        raise ValueError(f"Exchange calendar must include the warm-up from {WARMUP_START}")
    return calendar


def load_segment(db, products, calendar, begin, end, limits):
    days = [d for d in sorted(calendar) if begin <= d <= end]
    sessions = sorted(calendar)
    prior = dict(zip(sessions[1:], sessions))
    session_set = set(days)
    scope = "underlying IN (" + ",".join(literal(p) for p in products) + ")"
    rows = db.execute(f"""
        SELECT underlying, contract_code, multiplier, list_date, delist_date
        FROM v_cn_futures_contracts WHERE {scope} AND list_date <= ? ORDER BY contract_code
    """, [end]).fetchall()
    metadata = {code: (product, lot, listed, expiry) for product, code, lot, listed, expiry in rows}
    if len(metadata) != len(rows) or any(
            not standard_code(code, product, ALL_PRODUCT_SPECS[product].exchange)
            or lot is None or not isfinite(lot) or lot <= 0 or expiry is None or listed > expiry
            for product, code, lot, listed, expiry in rows):
        raise ValueError("Invalid or duplicate contract metadata")
    contracts = {code: Contract(code, expiry) for code, (_, _, _, expiry) in metadata.items()}
    listed = {p: min(d for u, _, _, d, _ in rows if p == u) for p in {row[0] for row in rows}}
    panel, routes, tape, warehouse = (defaultdict(dict) for _ in range(4))

    def active(code, product, day):
        row = metadata.get(code)
        return row and row[0] == product and row[2] <= day <= row[3]

    for d, p, code, next_code, oi_date in db.execute(f"""
        SELECT trade_date, underlying, dominant_contract, next_contract, oi_as_of
        FROM v_phase21_futures_roll WHERE {scope} AND trade_date BETWEEN ? AND ?
    """, [begin, end]).fetchall():
        if (d not in prior or prior[d] != oi_date or p in routes[d] or not active(code, p, d)
                or next_code is not None and (not active(next_code, p, d)
                                              or contracts[next_code].expiry <= contracts[code].expiry)):
            raise ValueError(f"{d} {p}: noncausal or invalid dominant/next contract route")
        routes[d][p] = tuple(contracts[c] for c in (code, next_code) if c is not None)
    for d, p, code, settle, lot, r20, r60, v20, v60, carry, destock, roll in db.execute(f"""
        SELECT trade_date, underlying, dominant_contract, settle, multiplier, ret_20d, ret_60d,
               vol_20d, vol_60d, carry_ann, destock_20d, is_roll_day
        FROM v_cn_futures_cta_panel WHERE {scope} AND trade_date BETWEEN ? AND ?
        ORDER BY trade_date, underlying
    """, [begin, end]).fetchall():
        if d not in session_set or p in panel[d] or code != routes[d][p][0].code:
            raise ValueError(f"{d} {p}: unexpected or duplicate futures signal")
        panel[d][p] = Signal(code, settle, lot, r20, r60, v20, v60, carry, destock, roll)
    for d, p, total, unit in db.execute(f"""
        SELECT trade_date, underlying, total_vol, unit FROM v_cn_futures_warehouse_receipts
        WHERE {scope} AND trade_date BETWEEN ? AND ?
    """, [begin, end]).fetchall():
        if d not in session_set or p in warehouse[d] or total is None or not isfinite(total) or total < 0 or not unit:
            raise ValueError(f"{d} {p}: invalid or duplicate warehouse observation")
        warehouse[d][p] = total

    if limits:
        files = ", ".join(literal(path.as_posix()) for path in limits)
        limit_scope = f"""
            SELECT l.* FROM read_parquet([{files}], filename=true) l
            JOIN v_cn_futures_contracts c USING (contract_code)
            WHERE {scope} AND l.trade_date BETWEEN ? AND ?
        """
        if db.execute(f"""
            SELECT count(*) FROM ({limit_scope}) l GROUP BY trade_date, contract_code
            HAVING count(*) <> count(DISTINCT filename) OR count(DISTINCT (up_limit, down_limit)) <> 1
                OR NOT bool_and(coalesce(isfinite(up_limit) AND isfinite(down_limit)
                                         AND up_limit > down_limit AND down_limit > 0, false))
            LIMIT 1
        """, [begin, end]).fetchone():
            raise ValueError("Invalid, duplicate or conflicting opening-limit evidence")
        relation = (f"(SELECT trade_date, contract_code, min(up_limit) AS up_limit, min(down_limit) AS down_limit "
                    f"FROM ({limit_scope}) l GROUP BY trade_date, contract_code)")
    else:
        relation = ("(SELECT NULL::DATE AS trade_date, NULL::VARCHAR AS contract_code, "
                    "NULL::DOUBLE AS up_limit, NULL::DOUBLE AS down_limit WHERE false)")
    for d, p, code, opened, settle, lot, up, down in db.execute(f"""
        SELECT b.trade_date, b.underlying, b.contract_code, b.open, b.settle, b.multiplier, l.up_limit, l.down_limit
        FROM (SELECT * FROM v_cn_futures_daily_bars WHERE {scope} AND trade_date BETWEEN ? AND ?) b
        LEFT JOIN {relation} l ON (b.trade_date, b.contract_code) = (l.trade_date, l.contract_code)
    """, [begin, end] * (2 if limits else 1)).fetchall():
        if (d not in session_set or code in tape[d] or not active(code, p, d) or lot != metadata[code][1]
                or settle is None or not isfinite(settle) or settle <= 0
                or opened is not None and (not isfinite(opened) or opened <= 0)):
            raise ValueError(f"{d} {code}: invalid or duplicate contract quote")
        tape[d][code] = Quote(opened, settle, lot, contracts[code].expiry, up, down)
    return panel, routes, tape, warehouse, listed, metadata, contracts


def validate_segment(segment, products, days, begin, end, evidence):
    panel, _, tape, warehouse, listed, metadata, _ = segment
    keys = {key for key in snapshot_gap_keys(OPENING_SNAPSHOT_GAPS, begin, end) if key[1] in metadata}
    isolated = keys - evidence.keys()
    for d, code in isolated:
        if quote := tape.get(d, {}).get(code):
            tape[d][code] = replace(quote, up_limit=None, down_limit=None)
    verified = validate_snapshot_gaps(sorted(keys), tape, evidence, quarantined=isolated)
    days = [d for d in days if begin <= d <= end]
    coverage, errors = {}, []
    for product in products:
        contracts = [(code, listing, expiry) for code, (underlying, _, listing, expiry) in metadata.items()
                     if underlying == product and expiry >= begin]
        counts = dict(expected_sessions=len(days), signal_sessions=0, missing_dominant=0,
                      invalid_dominant_limits=0, expected_contract_days=0, missing_contract_days=0,
                      contract_days_without_limits=0, contract_days_without_open=0,
                      carry_sessions=0, destock_sessions=0)
        missing_days, wsr_days = set(), []
        for day in days:
            quotes = tape.get(day, {})
            signal = panel.get(day, {}).get(product)
            if signal and signal.settle is not None and signal.contract in quotes:
                counts["signal_sessions"] += 1
                counts["carry_sessions"] += signal.carry is not None
                counts["destock_sessions"] += signal.destock is not None
                quote = quotes[signal.contract]
                if (day, signal.contract) not in isolated and (not has_opening_limits(quote) or
                        quote.open is not None and not quote.down_limit <= quote.open <= quote.up_limit):
                    counts["invalid_dominant_limits"] += 1
                    missing_days.add(day)
            else:
                counts["missing_dominant"] += 1
                missing_days.add(day)
            if product in warehouse.get(day, {}):
                wsr_days.append(day)
            for code, first, last in contracts:
                if first <= day <= last:
                    counts["expected_contract_days"] += 1
                    quote = quotes.get(code)
                    if quote is None:
                        counts["missing_contract_days"] += 1
                        missing_days.add(day)
                    else:
                        counts["contract_days_without_limits"] += (not has_opening_limits(quote) or
                            quote.open is not None and not quote.down_limit <= quote.open <= quote.up_limit)
                        counts["contract_days_without_open"] += quote.open is None
        wsr_gap_years = sorted({d.year for d in days} - {d.year for d in wsr_days})
        counts.update(listed=listed[product].isoformat() if product in listed else None,
                      warehouse_sessions=len(wsr_days), warehouse_missing_sessions=len(days) - len(wsr_days),
                      warehouse_first=wsr_days[0].isoformat() if wsr_days else None,
                      warehouse_last=wsr_days[-1].isoformat() if wsr_days else None,
                      warehouse_missing_years=wsr_gap_years,
                      first_gap=min(missing_days).isoformat() if missing_days else None)
        coverage[product] = counts
        if product not in listed or listed[product] > START:
            errors.append(f"{product}: missing pre-study listing metadata")
        if missing_days:
            errors.append(f"{product}: missing_dominant={counts['missing_dominant']}, "
                          f"missing_contract_days={counts['missing_contract_days']}, "
                          f"invalid_dominant_limits={counts['invalid_dominant_limits']}, first={min(missing_days)}")
        if wsr_gap_years:
            errors.append(f"{product}: no warehouse observations in {wsr_gap_years}")
    return dict(products=coverage, verified_snapshots=verified,
                quarantined_opening_limits=[dict(trade_date=d.isoformat(), contract=c) for d, c in sorted(isolated)],
                errors=errors)


def window_metrics(book, returns, begin, end):
    rows = [row for row in book.daily if begin <= row["day"] <= end]
    days = [row["day"] for row in rows]
    values = [returns[d] for d in days]
    fills = [fill for row in rows for fill in row["fills"]]
    friction = round(sum(fill.fee + fill.slippage for fill in fills), 2)
    result = metrics(days, values)
    vol = result["annual_volatility"]
    pnl = defaultdict(float, dict.fromkeys(book.buckets.values(), 0.))
    for row in rows:
        for name, value in row["bucket_pnl"].items():
            pnl[name] += value
    return dict(result, sharpe=float(np.mean(values) * VOL_SESSIONS / vol) if vol else None,
                active_session_ratio=sum(row["active_slots"] > 0 for row in rows) / len(rows),
                avg_margin_ratio=sum(row["margin_ratio"] for row in rows) / len(rows),
                max_margin_ratio=max(row["margin_ratio"] for row in rows),
                avg_leverage=sum(row["leverage"] for row in rows) / len(rows),
                max_leverage=max(row["leverage"] for row in rows),
                max_open_margin_ratio=max(row["open_margin"] / row["open_equity"] for row in rows),
                max_open_leverage=max(row["open_gross_notional"] / row["open_equity"] for row in rows),
                fills=len(fills), traded_lots=sum(abs(fill.lots) for fill in fills), friction_rmb=friction,
                fee_rmb=round(sum(fill.fee for fill in fills), 2),
                slippage_rmb=round(sum(fill.slippage for fill in fills), 2),
                friction_over_initial_capital=friction / book.capital,
                blocked_orders=sum(len(row["rejected_orders"]) for row in rows),
                bucket_pnl={name: round(value, 2) for name, value in sorted(pnl.items())},
                **{key: sum(row[key] for row in rows) for key in LIMIT_COUNTERS})


def lock_candidates(play):
    rows = []
    for model, tier in CANDIDATES:
        identity = dict(model=model, tier=tier)
        try:
            book = play(model, tier)
        except ValueError as exc:
            rows.append(dict(identity, status="ineligible", reason=str(exc)))
            continue
        summary = window_metrics(book, daily_returns(book), START, IS_END)
        eligible = (summary["active_session_ratio"] >= MIN_ACTIVE and summary["fills"] >= MIN_FILLS
                    and summary["missing_limit_orders"] == 0)
        rows.append(dict(identity, status="ok" if eligible else "ineligible", **summary))
    eligible = [row for row in rows if row["status"] == "ok"]
    winner = max(eligible, default=None, key=lambda row: (
        row["calmar"] if row["calmar"] is not None else float("inf") if row["net"] > 0 else float("-inf"),
        row["net"]))
    return rows, {key: winner[key] for key in ("model", "tier")} if winner else None


def portfolio_comparison(nav, cta_returns, begin, end):
    cta_days = sorted(cta_returns)
    prior_cta = dict(zip(cta_days[1:], cta_days))
    days, core, cta = [], [], []
    sessions = sorted(nav)
    for previous, day in zip(sessions, sessions[1:]):
        if begin <= day <= end and prior_cta.get(day) == previous:
            days.append(day)
            core.append(nav[day] / nav[previous] - 1.)
            cta.append(cta_returns[day])
    core, cta = np.asarray(core), np.asarray(cta)
    mixed = rebalance(days, core, cta, .8)
    base, blend = metrics(days, core), metrics(days, mixed)
    corr = float(np.corrcoef(core, cta)[0, 1]) if len(days) > 1 and core.std() and cta.std() else None
    delta = {key: blend[key] - base[key] if None not in (base[key], blend[key]) else None
             for key in ("max_drawdown", "calmar")}
    return dict(correlation=corr, core=base, blended=blend, delta=delta,
                cta_sessions=sum(begin <= day <= end for day in cta_returns),
                sign_permutation=paired_test(core, mixed))


def save_csv(path, rows, *, compressed=False):
    temp = path.with_suffix(path.suffix + ".tmp")
    open_file = gzip.open if compressed else open
    with open_file(temp, "wt", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
                             if isinstance(value, (dict, list)) else value for key, value in row.items()})
    temp.replace(path)


def report_text(result):
    def pct(value):
        return "—" if value is None else f"{value:.2%}"

    def number(value):
        return "—" if value is None else f"{value:.4f}"

    lock, windows, mixes = result["winner"], result["windows"], result["mixes"]
    lines = [
        f"# {result['preset']} Micro-CTA 离线研究", "",
        f"初始资金 ¥{result['capital']:,.0f}。IS 锁定 `{lock['model']}` / `{lock['tier']}`。"
        f"OOS 裁决 `{result['verdict']}`。市场 HTTP 请求数 {result['market_http_requests']}。", "",
        "| 窗口 | 首末交易日 | 会话 | 活跃占比 | 净收益 | CAGR | 最大回撤 | 年化波动 | 夏普 | Calmar | 日均 / 峰值保证金 | 日均 / 峰值杠杆 | 成交手数 | 摩擦 / 占初资 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, row in windows.items():
        lines.append(f"| {name} | {row['first']} 至 {row['last']} | {row['sessions']} | "
                     f"{pct(row['active_session_ratio'])} | {pct(row['net'])} | {pct(row['annual_return'])} | "
                     f"{pct(row['max_drawdown'])} | {pct(row['annual_volatility'])} | {number(row['sharpe'])} | "
                     f"{number(row['calmar'])} | {pct(row['avg_margin_ratio'])} / {pct(row['max_margin_ratio'])} | "
                     f"{row['avg_leverage']:.3f}x / {row['max_leverage']:.3f}x | {row['traded_lots']} | "
                     f"¥{row['friction_rmb']:,.2f} / {pct(row['friction_over_initial_capital'])} |")
    lines += ["", "## 80/20 组合", "",
              "使用 45 万元签发股票基线的共同单日收益。年初再平衡，按调整金额扣 10bp。"
              "股票序列截至各行所示最后配对日。独立策略夏普按零无风险利率计算。", "",
              "| 基线 | 窗口 | 日收益相关系数 | 配对数 | 最后配对日 | 原 / 组合最大回撤 | 原 / 组合 Calmar | 单侧 p |",
              "| --- | --- | ---: | ---: | --- | ---: | ---: | ---: |"]
    for name, spans in mixes.items():
        for window, row in spans.items():
            core, blend = row["core"], row["blended"]
            lines.append(f"| {name} | {window} | {number(row['correlation'])} | {core['sessions']} | "
                         f"{core['last']} | {pct(core['max_drawdown'])} / {pct(blend['max_drawdown'])} | "
                         f"{number(core['calmar'])} / {number(blend['calmar'])} | "
                         f"{number(row['sign_permutation']['p_upper'])} |")
    lines += ["", "## 纯多与趋势多空", "",
              "两类方向分别运行 K4 固定一手和 K3 档。纯多对照固定一手，K3 趋势多空可加至两手。", "",
              "| 方向与档位 | IS 净收益 | OOS 净收益 | OOS 最大回撤 | OOS 摩擦 |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for name, row in result["decomposition_2x2"].items():
        if "error" in row:
            lines.append(f"| {name} | — | — | — | {row['error']} |")
        else:
            oos = row["OOS"]
            lines.append(f"| {name} | {pct(row['IS']['net'])} | {pct(oos['net'])} | "
                         f"{pct(oos['max_drawdown'])} | ¥{oos['friction_rmb']:,.2f} |")
    long = result["decomposition_2x2"][f"{LONG_FIXED}/{lock['tier']}"]
    trend = result["decomposition_2x2"][f"{MODELS[0]}/{lock['tier']}"]
    if "OOS" in long and "OOS" in trend:
        oos_net = windows["OOS"]["net"]
        lines += ["", f"按锁定档位配对，OOS 锁定策略相对纯多的净收益差为 "
                  f"{100 * (oos_net - long['OOS']['net']):+.2f} 个百分点，相对纯趋势的差为 "
                  f"{100 * (oos_net - trend['OOS']['net']):+.2f} 个百分点。"
                  "两个对照同时改变持仓方向或目标品种，差值包含择时、品种选择和摩擦成本的共同影响。"]
    w1 = windows["W1"]
    failed = "、".join(name for name, passed in result["gates"].items() if not passed)
    lines += ["", "## 审计与裁决", "",
              (f"未通过的签发门槛为 {failed}。" if failed else "签发门槛全部通过。"),
              "OOS 独立策略对零收益的单侧块符号置换 "
              f"p={number(result['sign_permutation']['OOS']['p_upper'])}，200 次抽样，每块 20 个会话。",
              f"主账本 W1 缺板价拒单 {w1['missing_limit_orders']} 笔，方向封板拒单 "
              f"{w1['official_lock_orders']} 笔，开盘价不可用 {w1['unavailable_open_orders']} 笔。"
              f"入场后开盘峰值保证金 {pct(w1['max_open_margin_ratio'])}、杠杆 {w1['max_open_leverage']:.3f}x。",
              "信号需累计 65 个连续结算会话。每周收盘生成目标，使用次日起可成交的真实合约。"
              "开盘风险缩减按名义从大到小。结算越线使该回放失败。盘前板价隔离键保留在覆盖审计中。",
              "", "[年度收益与板块归因](micro_cta_yearly.csv) · [每日账本和逐笔成交](micro_cta_daily.csv.gz) · "
              "[覆盖审计](micro_cta_coverage_audit.json) · [IS 选型锁](micro_cta_is_lock.json)"]
    return "\n".join(lines) + "\n"


def study_results(book, play, lock, coverage):
    returns = daily_returns(book)
    windows = {name: window_metrics(book, returns, *span) for name, span in SPANS.items()}
    years = {str(year): window_metrics(book, returns, date(year, 1, 1), date(year, 12, 31))
             for year in sorted({d.year for d in returns})}
    tests = {}
    for window, (first, last) in SPANS.items():
        values = np.asarray([value for day, value in returns.items() if first <= day <= last])
        tests[window] = paired_test(np.zeros_like(values), values)
    benchmarks = read_benchmarks(END)[BASELINE_CAPITAL]
    if missing := [name for name in BENCHMARKS if not benchmarks.get(name)]:
        raise ValueError(f"Missing rebuilt signed benchmark NAV: {sorted(missing)}")
    mixes = {name: {window: portfolio_comparison(benchmarks[name], returns, *SPANS[window])
                    for window in ("IS", "OOS", "W1")} for name in BENCHMARKS}
    comparators = {}
    for model in (LONG_FIXED, MODELS[0]):
        for tier in TIERS:
            label = f"{model}/{tier}"
            try:
                comparison = play(model, tier)
            except ValueError as exc:
                comparators[label] = dict(error=str(exc))
            else:
                comparison_returns = daily_returns(comparison)
                comparators[label] = {name: window_metrics(comparison, comparison_returns, *span)
                                      for name, span in SPANS.items()}
    oos_mixes = [mix["OOS"] for mix in mixes.values()]
    quarantined = [key for span in coverage["windows"].values() for key in span["quarantined_opening_limits"]]
    gates = dict(
        positive_oos_net=windows["OOS"]["net"] > 0,
        both_oos_drawdowns_improve=all(row["delta"]["max_drawdown"] is not None
                                      and row["delta"]["max_drawdown"] > 0 for row in oos_mixes),
        both_oos_p_at_most_005=all(row["sign_permutation"]["p_upper"] is not None
                                  and row["sign_permutation"]["p_upper"] <= .05 for row in oos_mixes),
        complete_opening_limit_evidence=not quarantined and not book.missing_limit_orders,
    )
    benchmark_coverage = {name: dict(observations=len(benchmarks[name]), first=min(benchmarks[name]).isoformat(),
                                     last=max(benchmarks[name]).isoformat()) for name in BENCHMARKS}
    return dict(verdict="PASS_MICRO_CTA_OBSERVER_CANDIDATE" if all(gates.values()) else "ARCHIVE_ONLY",
                winner=lock["winner"], preset=lock["preset"], capital=book.capital, windows=windows, years=years,
                gates=gates, sign_permutation=tests, mixes=mixes, decomposition_2x2=comparators,
                benchmark_capital=BASELINE_CAPITAL, benchmark_coverage=benchmark_coverage,
                quarantined_opening_limits=quarantined, market_http_requests=0)


def run(args, network):
    require_runtime_guard()
    protected = verify_frozen_locks(ROOT, exact_lock_bytes=True)
    if (args.out / "micro_cta_verdict.json").exists():
        raise ValueError("Output already contains a Micro-CTA verdict. Choose a new directory.")
    coverage_file = args.out / "micro_cta_coverage_audit.json"
    coverage = dict(preset=args.preset, market_http_requests=0, windows={})
    products, buckets = MICRO_PRESETS[args.preset], MICRO_BUCKETS[args.preset]
    root = lake_root(ROOT)
    try:
        calendar = read_calendar(args.calendar)
        days = [d for d in sorted(calendar) if WARMUP_START <= d <= END]
        ordered = sorted(calendar)
        following = dict(zip(ordered, ordered[1:]))
        weekly = {d for d in days if calendar[d]}
        if args.opening_limits:
            limits = [path.resolve(strict=True) for path in args.opening_limits]
        else:
            limits = [path for path in (root / "followup_opening_limits/candidate.parquet",
                                       root / "cn_futures/opening_limits/part.parquet") if path.is_file()][:1]
            incremental = root / "cn_futures/opening_limits/incremental/part.parquet"
            if incremental.is_file():
                limits.append(incremental)
        if len(limits) != len(set(limits)) or any(not path.is_file() for path in limits):
            raise ValueError("Opening-limit inputs must be distinct local Parquet files")
        evidence = load_opening_limit_evidence(args.opening_limit_evidence)

        def inspect(db, name, load_from, begin, end):
            segment = load_segment(db, products, calendar, load_from, end, limits)
            coverage["windows"][name] = audit = validate_segment(segment, products, days, begin, end, evidence)
            audit.update(first=min(d for d in days if begin <= d <= end).isoformat(),
                         last=max(d for d in days if begin <= d <= end).isoformat())
            return segment

        def play_from(segment, sessions, model, tier):
            panel, routes, tape, _, _, _, contracts = segment
            return replay(sessions, panel, tape, weekly, start=START, model=model, tier=tier,
                          capital=args.capital, buckets=buckets, routes=routes, contracts=contracts, following=following)

        with connect(":memory:") as db:
            register_phase20(db, root)
            register_futures(db, root)
            earlier = inspect(db, "IS", WARMUP_START, START, IS_END)
            prefix = [d for d in days if d <= IS_END]
            if not args.coverage_only:
                if errors := coverage["windows"]["IS"]["errors"]:
                    raise ValueError("IS coverage failed. " + " | ".join(errors))
                candidates, winner = lock_candidates(lambda model, tier: play_from(earlier, prefix, model, tier))
                coverage["is_candidates"] = candidates
                if winner is None:
                    raise ValueError("No IS candidate passed the activity, fills and opening-limit gates")
                lock = dict(
                    preset=args.preset, capital=args.capital, winner=winner, candidates=candidates,
                    start=START.isoformat(), is_end=IS_END.isoformat(), oos_start=OOS_START.isoformat(),
                    warmup_sessions=WARMUP, buckets={name: list(codes) for name, codes in buckets.items()},
                    candidate_order=[list(pair) for pair in CANDIDATES],
                    selection_order=["calmar_desc", "net_desc", "candidate_order"],
                    gates=dict(min_active_session_ratio=MIN_ACTIVE, min_fills=MIN_FILLS, max_missing_limit_orders=0),
                    rules=dict(entry=ENTRY, retain=RETAIN, add=ADD, single_lot_cap=SINGLE_LOT_CAP,
                               bucket_cap=BUCKET_CAP, margin_cap=MARGIN_CAP, leverage_cap=LEVERAGE_CAP,
                               tiers={name: list(tier) for name, tier in TIERS.items()}))
                lock_path = args.out / "micro_cta_is_lock.json"
                if lock_path.exists() and json.loads(lock_path.read_bytes()) != lock:
                    raise ValueError("Existing IS lock differs. Choose a new output directory.")
                if not lock_path.exists():
                    dump(lock_path, lock)
            later = inspect(db, "OOS", OOS_START, OOS_START, END)
        if errors := [f"{name} {error}" for name, row in coverage["windows"].items() for error in row["errors"]]:
            raise ValueError("Coverage failed. " + " | ".join(errors))
        venues = {ALL_PRODUCT_SPECS[p].exchange for p in products}
        market_files = [root / "cn_futures" / file for file in
                        ("contracts.parquet", "dominant_map/part.parquet", "warehouse_receipts/part.parquet")]
        market_files.extend(path for venue in sorted(venues)
                            for path in sorted(root.glob(f"cn_futures/daily_bars/exchange={venue}/year=*/part.parquet")))
        coverage["input_sha256"] = dict(
            calendar=digest(args.calendar), opening_limits=[dict(file=p.name, sha256=digest(p)) for p in limits],
            opening_limit_evidence=digest(args.opening_limit_evidence) if args.opening_limit_evidence else None,
            quarantine_registry=digest(OPENING_SNAPSHOT_GAPS),
            lake={path.relative_to(root).as_posix(): digest(path) for path in market_files})
        coverage["status"] = "coverage_ok"
        if args.coverage_only:
            dump(coverage_file, coverage)
            return coverage
        entire = tuple(left | right for left, right in zip(earlier, later, strict=True))

        def play(model, tier):
            return play_from(entire, days, model, tier)

        book = play(**winner)
        locked = next(row for row in candidates if all(row[k] == value for k, value in winner.items()))
        replayed = window_metrics(book, daily_returns(book), START, IS_END)
        if any(replayed[key] != locked[key] for key in replayed):
            raise ValueError("Winner's IS ledger differs on continuous W1 replay")
        result = study_results(book, play, lock, coverage)
        if protected != verify_frozen_locks(ROOT, exact_lock_bytes=True) or network["market_http_requests"]:
            raise ValueError("Frozen identity or zero-HTTP guard failed")
        del coverage["is_candidates"]
        dump(coverage_file, coverage)
        yearly = [dict(year=year, **row) for year, row in result["years"].items()]
        daily = [dict(row, fills=[asdict(fill) for fill in row["fills"]]) for row in book.daily]
        save_csv(args.out / "micro_cta_yearly.csv", yearly)
        save_csv(args.out / "micro_cta_daily.csv.gz", daily, compressed=True)
        (args.out / "micro_cta_report.md").write_text(report_text(result), encoding="utf-8", newline="\n")
        dump(args.out / "micro_cta_verdict.json", result)
        return result
    except (OSError, RuntimeError, ValueError, KeyError, DuckDBError) as exc:
        coverage.update(status="failed", error=str(exc), **network)
        dump(coverage_file, coverage)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", choices=MICRO_PRESETS, default="micro4")
    parser.add_argument("--capital", type=float, default=100_000)
    parser.add_argument("--calendar", type=Path, default=lake_root(ROOT) / "phase24_calendar_20261203.csv")
    parser.add_argument("--opening-limits", type=Path, action="append",
                        help="Local official limit Parquet. Repeat for incremental partitions.")
    parser.add_argument("--opening-limit-evidence", type=Path, help="Verified CSV receipts for known quarantine keys")
    parser.add_argument("--coverage-only", action="store_true")
    parser.add_argument("--out", type=Path, help="Default is reports/phase24_micro_cta_10w/<preset>")
    args = parser.parse_args(argv)
    args.out = (args.out or OUT / args.preset).resolve()
    if not isfinite(args.capital) or args.capital <= 0:
        parser.error("--capital must be finite and positive")
    if args.out.is_relative_to(ROOT / "reports/phase24_futures_cta"):
        parser.error("The historical Phase 24 archive is read-only")
    with forbid_http() as network:
        try:
            args.out.mkdir(parents=True, exist_ok=True)
            with writer_lock(args.out):
                result = run(args, network)
        except (OSError, RuntimeError, ValueError, KeyError, DuckDBError) as exc:
            print(json.dumps(dict(status="failed", reason=str(exc), **network), ensure_ascii=False))
            return 1
        print(json.dumps(dict(status="coverage_ok" if args.coverage_only else "ok",
                              verdict=result.get("verdict"), **network)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
