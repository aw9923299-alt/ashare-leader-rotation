"""Run the pre-specified Phase 25 turnover controls on the sealed 20D forecasts."""

from collections import Counter, defaultdict
import csv
import gzip
import json
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.offline import digest, dump, load
from research.pit.pit_dataset import writer_lock
from research.v2.phase25_arena import allows_swap, feature_frames, tail_preserving_horizon_returns
from research.v2.phase25_turnover_attribution import MECHANISMS, UNIFORM_COST, replay_control
from research.v2.portfolio_blend import returns
from scripts import run_phase25_cost_calibration as sealed

OUT = sealed.OUT / "turnover_attribution"
MODELS = (sealed.MONTHLY, sealed.FIXED, sealed.RIDGE)
LABELS = dict(zip(MECHANISMS, ("无门槛", "原版_COST", "UNIFORM_35BP", "RETAIN_10", "MAX_1_SWAP"), strict=True))
DRAWS = 2000
SEED = 250235
BLOCK = 20


def bound_inputs():
    lock, verdict = (load(sealed.OUT / name) for name in ("is_lock.json", "verdict.json"))
    identity = verdict["is_lock_sha256"]
    assert digest(sealed.OUT / "is_lock.json") == digest(sealed.OUT / "phase25_cost_cal_is_lock.json") == identity
    assert (sealed.OUT / ".oos_started").read_text(encoding="utf-8").strip() == identity
    for name, sha in verdict["evidence_sha256"].items():
        assert digest(sealed.OUT / name) == sha, name
    assert sealed.protected_hashes() == lock["binding"]["protected_sha256"]
    for name, sha in lock["binding"]["study_sha256"].items():
        assert digest(sealed.ROOT / name) == sha, name
    paths, days = sealed.signed_inputs(sealed.ROOT)
    manifests = dict(PIT300=sealed.CN300_MANIFEST, ETF5=sealed.ETF5_MANIFEST, ETF9=sealed.ETF9_MANIFEST)
    assert {key: digest(paths[key] / name) for key, name in manifests.items()} == lock["binding"]["source_sha256"]
    return paths, days, lock, identity


def load_forecasts(market, industries, lock):
    days = market.days
    frames, _ = feature_frames(market, industries, len(days))
    frames = {day: frames[day] for day in sorted(market.month_end & frames.keys())}
    labels = {(i, 20): tail_preserving_horizon_returns(market.stock, i+1, 20) for i in frames if i+21 < len(days)}
    archived = load(sealed.OUT / "forecast_audit.json")["20D"]
    matched_days = {row["signal"] for row in archived[sealed.RIDGE] if row["matched"]}
    matched = {i for i in frames if days[i] in matched_days}
    assert len(matched) == len(matched_days)
    fitted = lock["ridge"]["20D"]
    schedule = {i: fitted["is_alpha_by_signal"][days[i]] for i in frames if days[i] <= lock["last"]}
    forecasts = {}
    for model, design in sealed.monthly_designs(frames, MODELS).items():
        samples = sealed.model_samples(frames, design, labels, 20)
        alpha = fitted["alpha"] if model == sealed.RIDGE else None
        forecasts[model] = sealed.causal_forecasts(design, samples, alpha, horizon=20,
                                                   alpha_by_signal=schedule if alpha is not None else None)
    reproduced = sealed.audit_forecasts({"20D": forecasts}, market, frames, matched)["20D"]
    assert reproduced == {model: archived[model] for model in MODELS}, "Sealed forecast differences"
    return sealed.replay_maps(frames, forecasts, matched), len(matched)


def read_signed_books():
    series, swaps = defaultdict(list), defaultdict(list)
    names = {*MODELS, *(sealed.gated(model) for model in MODELS)}
    with gzip.open(sealed.OUT / "daily_books.csv.gz", "rt", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["track"] == "20D" and row["model"] in names:
                series[int(row["capital_rmb"]), row["model"]].append((row["session"], int(row["prior_nav_cents"]),
                                                                   int(row["nav_cents"]), int(row["gross_cents"])))
    with (sealed.OUT / "swap_decisions.csv").open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["track"] == "20D" and row["model"] in names:
                swaps[int(row["capital_rmb"]), row["model"]].append((row["signal"], row["old"], row["new"],
                    int(row["allowed"]), float(row["advantage_bp"]) if row["advantage_bp"] else None,
                    float(row["cost_bp"]) if row["cost_bp"] else None))
    return series, swaps


def reconcile(book, market, series, swap_rows):
    dates = market.days[book["first"]:book["end"]]
    previous_nav = [book["initial"], *book["nav"][:-1]]
    assert list(zip(dates, previous_nav, book["nav"], book["daily_gross"], strict=True)) == series
    if swap_rows is not None:
        codes = market.stock.codes
        actual = [(d["day"], codes[r["old"]], codes[r["new"]], int(r["allowed"]), sealed.bp(r["advantage"]), sealed.bp(r["cost"]))
                  for d in book["decisions"] for r in d["swaps"]]
        assert actual == swap_rows


def stats_for(book, days):
    rows = {}
    for period, span in sealed.PERIODS.items():
        row = sealed.summary(sealed.book_window(book, days, span), days)
        decisions = [d for d in book["decisions"] if span[0] <= d["day"] <= span[1]]
        proposals = [r for d in decisions for r in d["swaps"]]
        row.update(proposed_swaps=len(proposals), allowed_swaps=sum(r["allowed"] for r in proposals),
                   forced_exits=sum(d["forced_exits"] for d in decisions),
                   voluntary_exits=sum(d["voluntary_exits"] for d in decisions))
        rows[period] = row
    return rows


def composition(book, market, industries, capital, model, mechanism, sessions):
    by_code = defaultdict(Counter)
    for (code, cents), days in book["held_marks"].items():
        by_code[code][cents] = days
    items, prices = [], []
    for code, hist in sorted(by_code.items()):
        # Multi-set of stock-session marks supports exact aggregation across names.
        marks = [cents for cents, n in sorted(hist.items()) for _ in range(n)]
        prices.extend(marks)
        items.append(dict(capital_rmb=capital, model=model, mechanism=mechanism, ts_code=market.stock.codes[code],
                          industry=industries[code], holding_sessions=len(marks), median_close_rmb=float(np.median(marks))/100,
                          price_5_7_sessions=sum(500 <= price <= 700 for price in marks),
                          close_cents_histogram=json.dumps(dict(sorted(hist.items())), separators=(",", ":"))))
    codes = sorted(items, key=lambda i: (-i["holding_sessions"], i["ts_code"]))
    return dict(holding_stock_sessions=len(prices), median_close_rmb=float(np.median(prices))/100,
                price_5_7_stock_session_pct=100*sum(r["price_5_7_sessions"] for r in items)/len(prices),
                bank_stock_session_pct=100*sum(r["holding_sessions"] for r in items if r["industry"] == "银行")/len(prices),
                bank_any_session_pct=100*book["bank_days"]/sessions,
                top3=[dict(code=r["ts_code"], holding_sessions=r["holding_sessions"]) for r in codes[:3]]), items


def gate_cross_check(book, industries, period):
    """Compare thresholds on the original portfolio's fixed candidate/holding pairs."""
    lo, hi = sealed.PERIODS[period]
    buckets = defaultdict(Counter)
    for d in book["decisions"]:
        if lo <= d["day"] <= hi:
            for row in d["swaps"]:
                price = row["old_close_cents"]
                accepts_uniform = row["advantage"] is not None and allows_swap(row["advantage"], 0., UNIFORM_COST)
                accepts_fees_only = (row["advantage"] is not None and row["tick_cost"] is not None and
                                     allows_swap(row["advantage"], 0., row["cost"] - row["tick_cost"]))
                band = "<5" if price < 500 else "5–7" if price <= 700 else ">7"
                for key in ("全部", band, "银行" if industries[row["old"]] == "银行" else "非银行"):
                    counts = buckets[key]
                    counts["proposed"] += 1
                    counts["original_allowed"] += row["allowed"]
                    counts["uniform_allowed"] += accepts_uniform
                    counts["uniform_only"] += accepts_uniform and not row["allowed"]
                    counts["original_only"] += row["allowed"] and not accepts_uniform
                    counts["fees_only_extra"] += accepts_fees_only and not row["allowed"]
    return {key: dict(counts) for key, counts in buckets.items()}


def infer(rows, books, days, oos_n):
    starts = np.arange(0, oos_n, BLOCK)
    rng = np.random.default_rng(SEED)
    switches = rng.integers(0, 2, size=(DRAWS, len(starts)), dtype=bool)
    for row in rows:
        capital, model, mechanism = (row[key] for key in ("capital_rmb", "model", "mechanism"))
        baseline = books[capital, model, "NO_GATE"]
        row.update(oos_delta_net_pp=0., paired_p=None, holm_p=None)
        if mechanism == "NO_GATE":
            continue
        candidate = books[capital, model, mechanism]
        reference_returns, candidate_returns = (returns(sealed.book_window(book, days, sealed.PERIODS["OOS"]))
                                                for book in (baseline, candidate))
        a, b = (np.add.reduceat(np.log1p(values), starts) for values in (reference_returns, candidate_returns))
        observed = float(np.exp(b.sum()) - np.exp(a.sum()))
        null = np.exp(np.where(switches, a, b).sum(axis=1)) - np.exp(np.where(switches, b, a).sum(axis=1))
        row.update(oos_delta_net_pp=100*observed, paired_p=(1+int(np.count_nonzero(null >= observed-1e-12)))/(DRAWS+1))
    for capital in sealed.CAPITALS:
        tests = sorted((r for r in rows if r["capital_rmb"] == capital and r["paired_p"] is not None), key=lambda r: r["paired_p"])
        high = 0.
        for i, row in enumerate(tests):
            high = max(high, min(1., (len(tests)-i)*row["paired_p"]))
            row["holm_p"] = high


def write_table(file, rows):
    with (OUT / file).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def write_daily(books, days):
    with gzip.open(OUT / "daily_books.csv.gz", "wt", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("capital_rmb", "model", "mechanism", "session", "prior_nav_cents", "nav_cents", "gross_cents"))
        for (capital, model, mechanism), book in books.items():
            prior = [book["initial"], *book["nav"][:-1]]
            for day, before, nav, gross in zip(days[book["first"]:book["end"]], prior, book["nav"], book["daily_gross"], strict=True):
                writer.writerow((capital, model, mechanism, day, before, nav, gross))


def report(verdict):
    def table(head, rows):
        return ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |",
                *("| " + " | ".join(map(str, row)) + " |" for row in rows), ""]

    def fmt(value, digits=2):
        return f"{value:.{digits}f}" if value is not None else "—"

    coverage = verdict["coverage"]
    stock = coverage["stock_coverage"]
    lines = ["# Phase 25 · 低换手机制归因", "",
             "三种新机制直接复用封存的 20D 月度排名与因果预期优势。模拟成交均使用同一 L3 账本和原滑点、费用、容量约束。"
             "三种控制分别固定 35 bp、扩大留仓缓冲到前 10 名、将可选换仓限制为每月一个槽。"
             "单槽机制优先排名最高的新候选，对应替出排名最低的可选持仓。失去资格的退出与空槽补入沿用原约束。", "",
             "以原 `retain=5` 无门槛为基准，配对块置换共 2,000 次、每块 20 会话，检验正向净收益。"
             "Holm 校正按资金档对 12 个基准对照共同进行。回放连续跨越 IS 和 OOS。", "",
             f"签发股票输入含 {stock['stocks']} 只历史股票、{stock['membership_rows']} 条成员记录和 {stock['sessions']} 个会话。"
             f"`stock_issues={coverage['stock_issues']}`，`etf_issues={coverage['etf_issues']}`，"
             f"`market_http_requests={verdict['market_http_requests']}`。本次未运行生产 v4.0 回放或复验 ETF 日份额。", "",
             "## 绩效与换手", ""]
    metrics = []
    held = []
    for row in verdict["runs"]:
        capital, model, mechanism = (row[k] for k in ("capital_rmb", "model", "mechanism"))
        is_row, oos, holdings = (row[k] for k in ("IS", "OOS", "held_composition"))
        metrics.append((capital, model, LABELS[mechanism], fmt(is_row["net_return_pct"]), fmt(oos["net_return_pct"]),
                        fmt(oos["max_dd_pct"]), fmt(oos["calmar"], 3), fmt(oos["ann_oneway_turnover_pct_true"]),
                        fmt(row["oos_delta_net_pp"]), fmt(row["holm_p"], 4)))
        if capital == sealed.CAPITALS[0]:
            top = ", ".join(f"{r['code']} ({r['holding_sessions']})" for r in holdings["top3"])
            held.append((model, LABELS[mechanism], oos["allowed_swaps"], fmt(holdings["median_close_rmb"]),
                         fmt(holdings["price_5_7_stock_session_pct"]), fmt(holdings["bank_stock_session_pct"]), top))
    lines += table(("资金元", "评分", "机制", "IS 净收益 %", "OOS 净收益 %", "OOS 最大回撤 %", "OOS Calmar",
                    "OOS 年化单边换手 %", "OOS 净收益差 pp", "Holm p"), metrics)
    lines += ["## OOS 持仓低价集中度 · 45 万元", "",
              "成交后收盘持有一只股票一会话记为一格。价格中位数按这些格等权，银行和 5–7 元占比以全部占用格为分母。"
              "放行统计以信号日计入窗口，含无门槛机制下接受的成对替换，空槽补入和资格退出单列于机器结果。", ""]
    lines += table(("评分", "机制", "放行换仓", "收盘价中位 元", "5–7 元占比 %", "银行持仓会话占比 %", "Top-3 代码（天数）"), held)
    lines += ["## 同一建议上的门槛比较", "",
              "固定原 COST 的建议对，把同一优势同时与原成本和 35 bp 比较。去一跳多放行仅从原估计中扣除双边每股一跳对应的金额，"
              "保持费用估计和建议对固定，用于量化一跳对门槛的直接影响。", ""]
    lines += table(("资金元", "评分", "窗口", "旧股价格或行业", "建议", "原放行", "35 bp 放行", "仅 35 bp 放行", "仅原放行", "去一跳多放行"),
                   [(r["capital_rmb"], r["model"], period, group, counts["proposed"], counts["original_allowed"],
                     counts["uniform_allowed"], counts["uniform_only"], counts["original_only"], counts["fees_only_extra"])
                    for r in verdict["runs"] if r["mechanism"] == "ORIGINAL_COST"
                    for period, groups in r["gate_cross_check"].items() for group, counts in groups.items()
                    if period == "OOS" or group in ("全部", "5–7")])
    lines += ["## 归因与范围", ""]
    indexed = {(row["capital_rmb"], row["model"], row["mechanism"]): row for row in verdict["runs"]}

    def by_capital(model, mechanism):
        return [indexed[capital, model, mechanism] for capital in sealed.CAPITALS]

    def deltas(model, mechanism):
        return " / ".join(f"{row['oos_delta_net_pp']:+.2f}" for row in by_capital(model, mechanism))

    lines += [f"- **ValueDiv。** 固定 35 bp 的 OOS 增益为 {deltas(sealed.MONTHLY, 'UNIFORM_35BP')} pp"
              f"（45 万 / 200 万），高于原 COST 的 {deltas(sealed.MONTHLY, 'ORIGINAL_COST')} pp。"
              f"纯秩缓冲的增益为 {deltas(sealed.MONTHLY, 'RETAIN_10')} pp。"
              "在固定 35 bp 下，45 万元账本仍全程持有银行股。价格敏感门槛对复现这条路径的 OOS 增益并非必要。",
              f"- **Fixed。** 两个纯秩控制都在降低相对无门槛的换手时取得更高 OOS 收益。"
              f"前 10 名缓冲增益为 {deltas(sealed.FIXED, 'RETAIN_10')} pp，单槽替换为 {deltas(sealed.FIXED, 'MAX_1_SWAP')} pp，"
              f"原 COST 为 {deltas(sealed.FIXED, 'ORIGINAL_COST')} pp。固定 35 bp 的换手最低，但 OOS Calmar 低于原 COST。",
              f"- **Ridge。** 固定 35 bp 的 OOS 增益降至 {deltas(sealed.RIDGE, 'UNIFORM_35BP')} pp，"
              f"原 COST 为 {deltas(sealed.RIDGE, 'ORIGINAL_COST')} pp，前 10 名缓冲为 {deltas(sealed.RIDGE, 'RETAIN_10')} pp。"
              "45 万元原 COST 从 IS 带入三只银行股，固定 35 bp 的起始组合只有一只银行股。"
              "原 COST 的 OOS 旧股 5–7 元建议对固定时，35 bp 仍是零放行。"
              "低换手幅度接近而绩效分化，说明进入 OOS 的组合和后续持仓身份影响了结果。", ""]
    cheap = indexed[sealed.CAPITALS[0], sealed.RIDGE, "ORIGINAL_COST"]["gate_cross_check"]["OOS"]["5–7"]
    lowest = min(row["holm_p"] for row in verdict["runs"] if row["holm_p"] is not None)
    lines += [f"45 万元 Ridge 的原 OOS 建议中有 {cheap['proposed']} 笔旧股处于 5–7 元。固定该批建议和原费用时，"
              f"去掉一跳估算项会多放行 {cheap['fees_only_extra']} 笔。这个门槛效应与组合路径差异同时存在，"
              f"当前回放无法量化两者各自贡献。24 个正向增益检验中，最低 Holm p 为 {lowest:.4f}。", ""]
    lines += ["", "各机制会同时改变卖出时机、持仓身份和成交额。对照提供机制证据，未做事后匹配换手率或行业权重。", "",
              "此前换仓对局部拟合、向原 γ 收缩和相邻成本档合并均为废弃探索，仅保留诊断档案。"
              "本轮和主逻辑均沿用 `cost_calibration_v2` 的原 20D 校准。", "",
              "[持仓按股票及收盘分布](held_composition.csv) · [逐日日账本](daily_books.csv.gz) · [机器可读结果](verdict.json)", ""]
    return "\n".join(lines)


def run():
    require_runtime_guard()
    old_files = [p for p in sealed.OUT.rglob("*") if p.is_file() and not p.is_relative_to(OUT)]
    before = {p: digest(p) for p in old_files}
    with forbid_http() as audit:
        paths, days, lock, identity = bound_inputs()
        market, _, _, _, industries, _ = sealed.baseline_context(sealed.ROOT, paths, days)
        (scores, forecasts), matched_months = load_forecasts(market, industries, lock)
        print(f"Verified {matched_months} sealed monthly forecasts per model", flush=True)
        series, swap_rows = read_signed_books()
        first, end = sealed.windows(days, sealed.PERIODS["OOS"])
        books, rows, held = {}, [], []
        for capital in sealed.CAPITALS:
            for model in MODELS:
                print(f"Replaying {capital} {model}", flush=True)
                for mechanism in MECHANISMS:
                    book = replay_control(market, sealed.SPANS["W1"], capital, scores[model], forecasts[model],
                                          industries, mechanism, oos_first=first)
                    if mechanism in ("NO_GATE", "ORIGINAL_COST"):
                        key = capital, sealed.gated(model) if mechanism == "ORIGINAL_COST" else model
                        reconcile(book, market, series[key], swap_rows[key] if mechanism == "ORIGINAL_COST" else None)
                    if mechanism == "MAX_1_SWAP":
                        assert all(d["voluntary_exits"] <= 1 for d in book["decisions"])
                    books[capital, model, mechanism] = book
                    mix, composition_rows = composition(book, market, industries, capital, model, mechanism, end-first)
                    held.extend(composition_rows)
                    extra = (dict(gate_cross_check={period: gate_cross_check(book, industries, period) for period in sealed.PERIODS})
                             if mechanism == "ORIGINAL_COST" else {})
                    rows.append(dict(capital_rmb=capital, model=model, mechanism=mechanism, held_composition=mix,
                                     oos_carry=book["oos_carry"], **stats_for(book, days), **extra))
        infer(rows, books, days, end-first)
        assert audit["market_http_requests"] == 0 and before == {p: digest(p) for p in old_files}
        assert sealed.protected_hashes() == lock["binding"]["protected_sha256"]
        result = dict(market_http_requests=0, source_is_lock_sha256=identity, source_files_preserved=len(old_files),
                      forecast_matched_months=matched_months, reconciled_baseline_books=12,
                      is_sessions=lock["sessions"], oos_sessions=end-first, oos_first=days[first], oos_last=days[end-1],
                      inference=dict(draws=DRAWS, block_sessions=BLOCK, seed=SEED, alternative="positive", holm_tests_per_capital=12),
                      mechanisms=dict(uniform_threshold_bp=10000*UNIFORM_COST, retain=5, wider_retain=10, slots=3, max_swaps=1),
                      implementation_sha256={name: digest(sealed.ROOT / name) for name in
                                             ("scripts/run_phase25_turnover_attribution.py",
                                              "research/v2/phase25_turnover_attribution.py", "tests/test_phase25_turnover_attribution.py")},
                      coverage=market.coverage, frozen_sha256={name: lock["binding"]["protected_sha256"][name] for name in
                                                               ("engine.py", "offline/engine.js", "engine_integrity.json")},
                      runs=rows)
        write_table("held_composition.csv", held)
        write_daily(books, days)
        (OUT / "report.md").write_text(report(result), encoding="utf-8", newline="\n")
        result["evidence_sha256"] = {name: digest(OUT / name) for name in ("report.md", "held_composition.csv", "daily_books.csv.gz")}
        dump(OUT / "verdict.json", result)
        print(json.dumps(dict(market_http_requests=0, runs=len(rows), evidenced_books=12, source_files_preserved=len(before))))


if __name__ == "__main__":
    with writer_lock(OUT):
        run()
