"""Replay the three 450k P0 mechanism draws nearest the locked median."""

import argparse
from collections import Counter, defaultdict
import csv
from math import isclose, log1p
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.offline import digest, dump, load
from research.v2.frictions import fees
from research.v2.phase10_factors import StockBook
from research.v2.phase20_satellite import baseline_context, book_window, summary
from research.v2.phase25_cost_calibration import causal_forecasts
from research.v2.phase26_std_turn import annual_log_difference, shuffle_groups, shuffled_designs
from research.v2.signed_baselines import signed_inputs
from research.v2.unified_book import STOCK
from scripts import run_phase26_std_turn_ablation as p0
from scripts.run_phase25_ridge_carry_gate import ReplayState, advance, daily_rows

OUT = p0.OUT / "median_placebo_attribution"
GATE = "NO_GATE"
CAPITAL = p0.PRIMARY


def publication_identity():
    return {path.name: digest(path) for path in sorted(p0.OUT.iterdir()) if path.is_file()}


def asset_equity(book, day):
    equity = Counter({code: cents for (sleeve, code), cents in book.account.pnl.items() if sleeve == STOCK})
    marks = book.market.close_ticks[STOCK][day]
    for code, position in book.positions.items():
        equity[code] += int(marks[code]) * position.shares
    return equity


def holdings(book):
    return {int(c): pos.shares for c, pos in sorted(book.positions.items())}


def replay(carry, first, end, rank):
    state = carry.fork()
    if state.fingerprint() != carry.fingerprint():
        raise ValueError("The P0 initial ledger clone differs")
    book = state.book
    market, industries = book.market, book.industries
    targets, orders, signals, securities, annual, daily, fills = {}, {}, {}, Counter(), Counter(), [], []
    previous = asset_equity(book, first - 1)
    prev_nav = book.nav[-1]

    def observe(ledger, i):
        positions = ledger.book.positions
        orders[i] = tuple((c, ledger.plan.get(c, (0, 0))[1], positions[c].shares if c in positions else 0,
                           positions[c].locked if c in positions else 0) for c in sorted(ledger.pending))
        if i - 1 in rank:
            targets[i] = tuple(sorted(ledger.chosen))
            signals[i] = dict(before=holdings(book), target=tuple(map(int, ledger.chosen)), held={}, fills=[])

    for i in range(first, end):
        start_fill = len(book.account.fills)
        previous_stats = book.account.stats.copy()
        advance(state, i, i + 1, GATE, rank, {}, observe=observe)
        nav, session = book.nav[-1], market.days[i]
        after = holdings(book)
        new_fills = book.account.fills[start_fill:]
        fills.extend(new_fills)
        if i in signals:
            signals[i].update(held=after, fills=new_fills)
        marked = asset_equity(book, i)
        change = marked.copy()
        change.subtract(previous)
        expense = Counter()
        for f in new_fills:
            commission, stamp, transfer = fees(f["gross_cents"], session, sell=f["sell"], etf=False, transfer=True)
            if f["settlement"] and commission + stamp + transfer > f["gross_cents"]:
                commission = f["gross_cents"] - stamp - transfer
            slip = 0 if f["settlement"] else abs(f["gross_cents"] - f["shares"] * int(market.open_ticks[STOCK][i, f["code"]]))
            expense.update(dict(commission_cents=commission, stamp_cents=stamp, transfer_fee_cents=transfer, slippage_cents=slip))
            change[f["code"]] += commission + stamp + transfer + slip
        for name, amount in expense.items():
            if amount != book.account.stats[name] - previous_stats[name]:
                raise ValueError(f"Fill costs do not reconcile on {session} for {name}")
        tax = book.account.stats["dividend_tax_cents"] - previous_stats["dividend_tax_cents"]
        cash_interest = book.account.stats["cash_interest_cents"] - previous_stats["cash_interest_cents"]
        variation = nav - prev_nav
        if variation != sum(change.values()) - expense.total() - tax + cash_interest:
            raise ValueError(f"Daily attribution does not reconcile to the cent on {session}")
        log_change = log1p(variation / prev_nav)
        weight = (log_change / variation if variation else 1 / prev_nav) * 100 * 242 / (end - first)
        bank = sum(int(market.close_ticks[STOCK][i, c]) * n for c, n in after.items() if industries[c] == "银行")
        bank_pnl = sum(v for c, v in change.items() if industries[c] == "银行")
        for c, amount in change.items():
            securities[c] += amount * weight
        annual.update({"bank": bank_pnl * weight, "other_stock": (sum(change.values()) - bank_pnl) * weight,
                       "commission_tax_transfer": -sum(expense[k] for k in ("commission_cents", "stamp_cents", "transfer_fee_cents")) * weight,
                       "slippage": -expense["slippage_cents"] * weight, "dividend_tax_and_cash_interest": (cash_interest - tax) * weight})
        daily.append(dict(day=session, prior_nav_cents=prev_nav, nav_cents=nav, log_return=log_change,
                          bank_pct=100*bank/nav, gross_cents=book.daily_gross[-1], fills=len(new_fills),
                          brokerage_fees_cents=expense.total()-expense["slippage_cents"], slippage_cents=expense["slippage_cents"],
                          bank_log_pp=bank_pnl*weight, other_stock_log_pp=(sum(change.values())-bank_pnl)*weight,
                          held=" ".join(f"{market.stock.codes[c]}:{n}" for c, n in after.items())))
        previous, prev_nav = marked, nav

    result = book.result()
    metrics = summary(book_window(result, market.days, p0.OOS), market.days)
    metrics.update(bank_weight_pct=float(np.mean([d["bank_pct"] for d in daily])), fills=len(fills),
                   gross_rmb=sum(d["gross_cents"] for d in daily) / 100,
                   trading_fees_rmb=sum(d["brokerage_fees_cents"] for d in daily) / 100,
                   slippage_rmb=sum(d["slippage_cents"] for d in daily) / 100)
    if not isclose(annual.total(), sum(d["log_return"] for d in daily) * 100 * 242 / len(daily), abs_tol=1e-10):
        raise ValueError("Linked P&L does not reconcile to annualized log growth")
    return dict(state=state, metrics=metrics, daily=daily, signals=signals, securities=securities, attribution=annual,
                orders=orders, targets=targets, fills=p0.trade_signature(fills, market.days, first), detailed_fills=fills)


def rank_maps(frames, forecasts, decisions):
    return p0.sealed.replay_maps(frames, forecasts, decisions)[0]


def positions_in_rank(score):
    return {int(c): i for i, c in enumerate(sorted(score, key=lambda c: (-score[c], int(c))), 1)}


def rank_shift(rank, actual, days, first, end):
    stats = {}
    for name, values in rank.items():
        if name == "A":
            continue
        changes, p5 = [], []
        for i in sorted(values):
            if first <= i + 1 < end:
                old, new = (positions_in_rank(rows[i]) for rows in (rank["A"], values))
                if old.keys() != new.keys():
                    raise ValueError("The eligible universes differ")
                changes.extend(abs(old[c] - new[c]) for c in old)
                p5.append(sum(new[c] <= 5 for c in old if old[c] <= 5))
        funnel, _ = p0.funnel({"A": rank["A"], "B": values}, {"A": actual["A"], "B": actual[name]}, days, first, end)
        stats[name] = dict(funnel, average_abs_rank_shift=float(np.mean(changes)),
                           average_top5_overlap=float(np.mean(p5)))
    return stats


def monthly_differences(actual, rank, days, first, end):
    openings = sorted(i + 1 for i in rank["A"] if first <= i + 1 < end)
    # Include the January carry interval ahead of the first OOS rebalance.
    boundaries = sorted({first, end, *openings})
    rows = []
    for i, next_i in zip(boundaries, boundaries[1:]):
        for name, run in actual.items():
            a = actual["A"]["daily"][i-first:next_i-first]
            b = actual["B"]["daily"][i-first:next_i-first]
            c = run["daily"][i-first:next_i-first]
            scale = 100 * 242 / (end-first)
            rows.append(dict(opening=days[i], last=days[next_i-1], run=name, sessions=len(c),
                             contribution_vs_a_pp=scale*sum(x["log_return"]-y["log_return"] for x,y in zip(c,a,strict=True)),
                             contribution_vs_real_pp=scale*sum(x["log_return"]-y["log_return"] for x,y in zip(c,b,strict=True)),
                             bank_weight_pct=float(np.mean([d["bank_pct"] for d in c])), gross_rmb=sum(d["gross_cents"] for d in c)/100,
                             actual_fills=sum(d["fills"] for d in c)))
    return rows


def verify_original(actual, p0_verdict):
    archive = defaultdict(list)
    with (p0.OUT / "oos_daily_books.csv").open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if int(row["capital"]) == CAPITAL and row["gate"] == GATE:
                archive[row["arm"]].append(row)
    for arm in ("A", "B"):
        for d, old in zip(actual[arm]["daily"], archive[arm], strict=True):
            if d["day"] != old["session"] or any(d[k] != int(old[k]) for k in ("prior_nav_cents", "nav_cents", "gross_cents", "fills")):
                raise ValueError(f"Original {arm} ledger differs on {d['day']}")
            if d["bank_pct"] != float(old["bank_pct"]):
                raise ValueError(f"Original {arm} bank exposure differs on {d['day']}")
    if p0_verdict["is_lock_sha256"] != digest(p0.OUT / "is_lock.json"):
        raise ValueError("P0 verdict is not bound to its experiment lock")


def report(metrics, stats, annual, cases, median_name, swaps, shared_names):
    med = metrics[median_name]
    real = metrics["B"]
    stock_delta = annual[median_name]["other_stock"] - annual["B"]["other_stock"]
    lines = ["# P0 中位数附近的机制安慰剂归因", "",
             f"中位抽样 {median_name} 相对真实列多 **{med['delta_pp']-real['delta_pp']:+.4f} pp/年**。"
             f"非银行股票的盯市和股息贡献 **{stock_delta:+.4f} pp/年**。"
             f"银行权重从 {real['bank_weight_pct']:.2f}% 降至 {med['bank_weight_pct']:.2f}%，"
             f"年化单边换手从 {real['ann_oneway_turnover_pct_true']:.2f}% 升至 {med['ann_oneway_turnover_pct_true']:.2f}%。", "",
             "按与 199 次抽样中位数的绝对距离取最近三次。45 万档、三槽 `NO_GATE`、2023-01-20 同一账本起步。"
             "按原种子推进到相应抽样，仅对入选抽样重训并回放。A 和真实 B 与 P0 每日账本对账，三次抽样与原存档 Δg 对账。", "",
             "## 排序到成交", "",
             "| 账户 | Δg pp/年 vs A | 平均名次位移 | 前五变化月 | 三槽目标变化月 | 持仓名单变化日 | 成交差异日 | 逐笔成交 | 银行/NAV % | 年化换手 % |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, m in metrics.items():
        f = stats.get(name, {})
        ranking = f"{f['average_abs_rank_shift']:.2f}" if f else "—"
        lines.append(f"| {name} | {m['delta_pp']:+.4f} | {ranking} | {f.get('top5', '—')} | {f.get('target', '—')} | "
                     f"{m['different_holding_days']} | {f.get('fill_days', '—')} | {m['fills']} | {m['bank_weight_pct']:.2f} | "
                     f"{m['ann_oneway_turnover_pct_true']:.2f} |")
    lines += ["", "平均位移按同月共同资格股计算。持仓变化比较收盘持股证券的集合。成交差异日比较逐笔代码、买卖、股数、价格和清算标志。",
              "", "## 相对真实 B 的年化对数收益差", "",
              "| 抽样 | 银行市值变动与股息 | 其他股票市值变动与股息 | 佣金印花及过户 | 滑点 | 股息税及现金利息 | 合计 pp/年 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    cols = ("bank", "other_stock", "commission_tax_transfer", "slippage", "dividend_tax_and_cash_interest")
    for name in metrics:
        if name in ("A", "B"):
            continue
        delta = [annual[name][key] - annual["B"][key] for key in cols]
        lines.append(f"| {name} | " + " | ".join(f"{x:+.4f}" for x in (*delta, sum(delta))) + " |")
    lines += ["", "逐日按分解出证券盯市及含应收股息的变动、成交费用、相对开盘价的滑点和账户税息。"
              "每项用当日相同的对数链接权重折算，合计精确回到 Δg。行业归因同时反映选股、仓位大小和持有时间。", ""]
    if shared_names:
        common = shared_names[0]
        values = "、".join(f"{name} {pp:+.4f}" for name, pp in common["delta_pp"].items())
        lines += [f"三次抽样共同的最大正贡献证券为 {common['code']}（{common['industry']}），"
                  f"相对真实 B 的贡献分别为 {values} pp/年。", ""]
    for key, title in (("first", "首个三槽分歧"), ("strongest", "中位抽样相对真实列贡献最大的持有期")):
        case = cases[key]
        lines += [f"## {title}", "", f"{case['opening']} 至 {case['last']}，{median_name} 相对真实 B 为 "
                  f"{case['contribution_vs_real_pp']:+.4f} pp/年（对全窗 Δg 的贡献）。", "",
                  "| 账户 | 开盘前持仓 | 目标（括号内为该月全池排名） | 当日实际成交 | 收盘持仓 |",
                  "| --- | --- | --- | --- | --- |"]
        for name, s in case["snapshots"].items():
            lines.append(f"| {name} | {s['before']} | {s['targets']} | {s['fills']} | {s['held']} |")
        lines.append("")
    lines += ["关键期目标股在两条实际排序中的名次", "", "| 证券 | 真实 B | 中位抽样 |", "| --- | ---: | ---: |"]
    for row in cases["strongest"]["target_ranks"]:
        lines.append(f"| {row['code']} | {row['B']} | {row[median_name]} |")
    lines += ["", "### 只互换这一期的排序", "",
              "各自保留原带仓和其他月份排序，只在上述持有期开始时使用对方的排序。换仓之前的净值、成交额与持仓逐日对账。", "",
              "| 原账户 → 该期排序来源 | 改变当期的全窗年化贡献 pp | 改变完整 OOS Δg pp/年 |",
              "| --- | ---: | ---: |"]
    for row in swaps:
        lines.append(f"| {row['account']} → {row['source']} | {row['interval_pp']:+.4f} | {row['full_pp']:+.4f} |")
    lines += ["", "这三次重放取自事后已知的中位数附近。分层随机化保留了跨层的分布，重训还会改变原 11 列的系数。"
              "归因针对这三条历史持仓路径。", ""]
    lines += ["[逐月收益与持仓传导](monthly.csv) · [逐日持仓和银行权重](daily.csv) · [逐笔模拟成交](fills.csv) · "
              "[逐证券归因](security_attribution.csv) · [验证摘要](summary.json)", ""]
    return "\n".join(lines)


def examples(actual, rank, months, market, median_name):
    index = {day: i for i, day in enumerate(market.days)}
    def snapshot_row(row):
        start = index[row["opening"]]
        detail = {}
        for name in ("A", "B", median_name):
            rec = actual[name]["signals"][start]
            ordering = positions_in_rank(rank[name][start-1])
            detail[name] = dict(
                before="、".join(f"{market.stock.codes[c]} {n:,}" for c, n in rec["before"].items()) or "—",
                targets="、".join(f"{market.stock.codes[c]} ({ordering[c]})" for c in rec["target"]),
                fills="、".join(f"{'卖' if f['sell'] else '买'} {market.stock.codes[f['code']]} {f['shares']:,} @ {f['price']/100:.2f}"
                               for f in rec["fills"]) or "—",
                held="、".join(f"{market.stock.codes[c]} {n:,}" for c, n in rec["held"].items()) or "—")
        pair = ("B", median_name)
        combined = {c for name in pair for c in actual[name]["signals"][start]["target"]}
        orders = {name: positions_in_rank(rank[name][start-1]) for name in pair}
        target_ranks = [dict(code=market.stock.codes[c], **{name: orders[name][c] for name in pair}) for c in sorted(combined)]
        return dict(row, snapshots=detail, target_ranks=target_ranks)
    med = [row for row in months if row["run"] == median_name and index[row["opening"]] in actual[median_name]["signals"]]
    first = next(row for row in med if set(actual[median_name]["signals"][index[row["opening"]]]["target"])
                 != set(actual["B"]["signals"][index[row["opening"]]]["target"]))
    return dict(first=snapshot_row(first), strongest=snapshot_row(max(med, key=lambda row: row["contribution_vs_real_pp"])))


def swap_signal(carry, first, end, rank, actual, case, median, days):
    opening = days.index(case["opening"])
    stop = days.index(case["last"]) + 1
    rows = []
    for account, source in (("B", median), (median, "B")):
        altered = rank[account] | {opening - 1: rank[source][opening - 1]}
        swapped = replay(carry, first, end, altered)
        baseline = actual[account]
        cut = opening - first
        if swapped["daily"][:cut] != baseline["daily"][:cut]:
            raise ValueError("Single-signal intervention changed the prior replay")
        interval = slice(cut, stop-first)
        delta = sum(a["log_return"] - b["log_return"] for a, b in zip(swapped["daily"][interval], baseline["daily"][interval], strict=True))
        full = annual_log_difference(p0.equity_path(baseline["state"], first), p0.equity_path(swapped["state"], first))
        rows.append(dict(account=account, source=source, interval_pp=100*242/(end-first)*delta, full_pp=100*full))
    return rows


def run(out):
    before = publication_identity()
    p0_verdict = load(p0.OUT / "verdict.json")
    lockfile = p0.OUT / "is_lock.json"
    locked = load(lockfile)["binding"]
    paths, days = signed_inputs(p0.ROOT)
    if (p0.binding(paths) != locked or (p0.OUT / ".oos_started").read_text().strip() != digest(lockfile)
            or p0_verdict["is_lock_sha256"] != digest(lockfile)):
        raise ValueError("P0 code, source data or publication differs from the sealed lock")
    with (p0.OUT / "mechanism_draws.csv").open(encoding="utf-8", newline="") as stream:
        draws = {int(r["draw"]): float(r[str(CAPITAL)]) for r in csv.DictReader(stream)}
    if len(draws) != p0.MECH_DRAWS or not isclose(float(np.median(list(draws.values()))),
                                                 p0_verdict["mechanism"][str(CAPITAL)]["null_median"], abs_tol=1e-14):
        raise ValueError("The archived mechanism distribution differs from P0")
    ordered = sorted(draws, key=draws.get)
    mid = len(ordered)//2
    center = ordered[mid]
    selected = ordered[mid-1:mid+2]
    print(f"Selected draws {selected}, median={center}", flush=True)

    market, _, _, _, industries, _ = baseline_context(p0.ROOT, paths, days)
    first, end = p0.windows(days, p0.OOS)
    frames, _ = p0.frame_inputs(market, industries)
    labels = p0.labels_for(frames, market.stock, end)
    designs, samples = p0.model_inputs(frames, labels)
    forecasts, schedule = p0.fitted_arms(designs, samples, locked, days)
    archive = load(p0.sealed.OUT / "forecast_audit.json")["20D"][p0.sealed.RIDGE]
    matched_days = {row["signal"] for row in archive if row["matched"]}
    matched = {i for i in frames if days[i] in matched_days}
    rank = rank_maps(frames, forecasts, matched)
    carry = ReplayState(StockBook(market, p0.W1, CAPITAL, 3, detail=True, industries=industries))
    advance(carry, carry.book.first, first, GATE, rank["A"], {})
    if carry.fingerprint() != load(p0.OUT / "checkpoints.json")[str(CAPITAL)]["full_state_sha256"]:
        raise ValueError("The P0 carry does not match the original full ledger fingerprint")
    actual = {name: replay(carry, first, end, orders) for name, orders in rank.items()}
    verify_original(actual, p0_verdict)

    strata = {i: shuffle_groups(data) for i, (_, data) in frames.items()}
    rng = np.random.default_rng(p0.MECH_SEED)
    for j in range(1, max(selected)+1):
        x = shuffled_designs(designs["B"], strata, rng)
        if j not in selected:
            continue
        placebo = {i: (x[i], y, available) for i, (_, y, available) in samples["B"].items()}
        fitted = causal_forecasts(x, placebo, locked["ridge_alpha"], horizon=p0.HORIZON, alpha_by_signal=schedule)
        name = f"P{j:03d}"
        rank.update(rank_maps(frames, {name: fitted}, matched))
        actual[name] = replay(carry, first, end, rank[name])
        delta = annual_log_difference(p0.equity_path(actual["A"]["state"], first), p0.equity_path(actual[name]["state"], first))
        if not isclose(delta, draws[j], abs_tol=1e-14, rel_tol=0):
            raise ValueError(f"Draw {j} differs from the archived mechanism outcome")
        print(f"Reconciled draw {j}: {100*delta:+.6f} pp/year", flush=True)

    stats = rank_shift(rank, actual, days, first, end)
    annual = {name: rows["attribution"] for name, rows in actual.items()}
    metrics = {name: rows["metrics"] | {"delta_pp": annual[name].total() - annual["A"].total(),
                "different_holding_days": sum({t.split(":")[0] for t in a["held"].split()}
                                              != {t.split(":")[0] for t in b["held"].split()}
                                              for a,b in zip(actual["A"]["daily"], rows["daily"], strict=True))}
               for name, rows in actual.items()}
    months = monthly_differences(actual, rank, days, first, end)
    median_name = f"P{center:03d}"
    cases = examples(actual, rank, months, market, median_name)
    swaps = swap_signal(carry, first, end, rank, actual, cases["strongest"], median_name, days)
    placebos = [f"P{i:03d}" for i in selected]
    common = set.intersection(*(set(actual[name]["securities"]) for name in placebos))
    shared_names = []
    for c in sorted(common):
        gains = {name: actual[name]["securities"][c] - actual["B"]["securities"][c] for name in placebos}
        if min(gains.values()) > 0:
            shared_names.append(dict(code=market.stock.codes[c], industry=industries[c], delta_pp=gains))
    shared_names.sort(key=lambda r: -min(r["delta_pp"].values()))
    if publication_identity() != before:
        raise ValueError("The original P0 publication changed during replay")
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "daily.csv", [dict(run=name, **d) for name, rows in actual.items() for d in rows["daily"]])
    p0.write_table(out / "monthly.csv", months)
    p0.write_table(out / "fills.csv", [dict(run=name, **(f | {"code":market.stock.codes[f["code"]]}))
                                       for name, rows in actual.items() for f in rows["detailed_fills"]])
    p0.write_table(out / "security_attribution.csv", [dict(run=name, code=market.stock.codes[c], industry=industries[c],
                                                           annual_log_pp=value) for name, rows in actual.items()
                                                       for c, value in sorted(rows["securities"].items()) if value])
    dump(out / "summary.json", dict(selected_draws=selected, median_draw=center, p0_sha256=before,
                                     capital_rmb=CAPITAL, sessions=end-first, first=days[first], last=days[end-1],
                                     metrics=metrics, ranking=stats, annual_attribution=annual, examples=cases,
                                     single_signal_swap=swaps, shared_positive_securities=shared_names,
                                     market_coverage=market.coverage, market_http_requests=0))
    (out / "report.md").write_text(report(metrics, stats, annual, cases, median_name, swaps, shared_names),
                                   encoding="utf-8", newline="\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    require_runtime_guard()
    out = args.out.resolve()
    if out.exists():
        parser.error("Choose a new output directory")
    with forbid_http() as audit:
        run(out)
        if audit["market_http_requests"]:
            raise ValueError("The diagnostic attempted a market HTTP request")
    print(f"Diagnostic written to {out}", flush=True)


if __name__ == "__main__":
    main()
