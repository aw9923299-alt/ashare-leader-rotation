"""Recheck PR #33 at higher permutation resolution using its signed historical inputs."""

import argparse
import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.catalog import connect, literal
from research.lake.cn_native_factors import HOLDERS, NATIVE, SIGNAL_UNIVERSE
from research.lake.offline import digest, dump, load
from research.v2.frictions import notional
from research.v2.phase14_books import BASE, defense_replay, select
from research.v2.phase20_extremes_resonance import windows
from research.v2.phase20_satellite import book_window
from research.v2.phase25_native_factors import NATIVE_MODELS, holder_veto, native_signals
from research.v2.signed_baselines import signed_inputs
from research.v2.unified_book import ETF, STOCK
from scripts import run_phase25_native_study as study

SIGNED = study.NATIVE_OUT / "pr33_revalidation_20261206"
OUT = study.NATIVE_OUT / "pr33_high_res_recheck"
FAMILIES = {"COST_2X2": 16, "NATIVE": 34}
METRICS = ("net", "calmar")
N1 = NATIVE_MODELS[0]


def snapshot(directory):
    return {path.name: digest(path) for path in sorted(directory.iterdir()) if path.is_file()}


def load_signed_study(lake, paths):
    published = load(SIGNED / "phase25_publication_receipt.json")
    before = snapshot(SIGNED)
    if any(before.get(name) != sha for name, sha in published["files_sha256"].items()):
        raise ValueError("PR #33 original publication differs from its signed receipt")
    lock = load(SIGNED / "phase25_is_lock.json")
    protocol = json.loads(json.dumps(study.PROTOCOL))
    protocol["significance"] = lock["protocol"]["significance"]
    if protocol != lock["protocol"] or study.BLOCK != lock["protocol"]["significance"]["block_sessions"]:
        raise ValueError("The replay protocol differs from PR #33")
    manifests = {key: digest(paths[key] / name) for key, name in
                 zip(("PIT300", "ETF5", "ETF9"), (study.CN300_MANIFEST, study.ETF5_MANIFEST, study.ETF9_MANIFEST), strict=True)}
    if manifests != lock["source_sha256"]:
        raise ValueError("A compiled input differs from PR #33")
    if any(digest(study.ROOT / name) != sha for name, sha in lock["study_sha256"].items()
           if name != "scripts/run_phase25_native_study.py"):
        raise ValueError("PR #33 strategy or native data processing code differs")
    if not study.signal_universe_current(lake, paths["PIT300"]) or study.native_coverage(lake) != lock["native_coverage"]:
        raise ValueError("The native signal universe or data receipts differ from PR #33")
    return lock, load(SIGNED / "phase25_verdict.json"), before


class BookAudit:
    def __init__(self, market, first, end, industries, defense, vetoes):
        self.market, self.first, self.end = market, first, end
        self.industries, self.defense, self.vetoes = industries, defense, vetoes
        self.positions, self.pnl, self.veto_signals = {}, {}, {}

    def selection(self, signal, opening, held, budget, chosen):
        vetoes = self.vetoes.get(signal)
        if not vetoes:
            return
        original = select(self.defense[signal], held, self.market.close_ticks[STOCK][signal], budget, self.industries, BASE)
        excluded = [c for c in original if c in vetoes and c not in chosen]
        if excluded:
            self.veto_signals[signal] = (opening, excluded)

    def close(self, i, account, nav):
        if i < self.first - 1:
            return
        pnl = account.pnl.copy()
        self.positions[i] = {}
        for sleeve, positions in enumerate(account.positions):
            for code, position in positions.items():
                self.positions[i][sleeve, code] = position.shares
                pnl[sleeve, code] += notional(int(self.market.close_ticks[sleeve][i, code]), position.shares, sleeve == ETF)
        pnl[None] = account.stats["cash_interest_cents"] - account.stats["dividend_tax_cents"]
        if sum(pnl.values()) != nav - account.initial:
            raise ValueError("N1 security P&L does not reconcile to the cent")
        if i in (self.first - 1, self.end - 1):
            self.pnl[i] = pnl


def n1_attribution(capital, books, context, frames):
    market, settings, defense, attack, industries, _ = context
    days = market.days
    span = study.SPANS["W1"]
    first, end = windows(days, study.SPANS["OOS"])
    screened, _, _ = native_signals(frames)
    n1_defense = {i: tuple(c for c in rank if c in screened.get(i, ())) for i, rank in defense.items()}
    vetoes = {i: set(names[holder_veto(fields["de_ratio_90d"])]) for i, (names, fields) in frames.items() if i in defense}
    candidate, reference = (BookAudit(market, first, end, industries, defense, values) for values in (vetoes, {}))
    for key, ranks, audit in ((N1, n1_defense, candidate), ("E4M", defense, reference)):
        replay = defense_replay(market, span, capital, settings, BASE, ranks, attack, industries, audit=audit)
        for field in ("nav", "cash", "daily_gross"):
            if not np.array_equal(replay[field], books[key][field]):
                raise ValueError(f"N1 attribution reproducer differs from the {key} {field} ledger")

    names = (market.stock.codes, market.etf.codes)
    holdings = [i for i in range(first, end) if candidate.positions[i] != reference.positions[i]]
    stock_holdings = [i for i in holdings if {c for s, c in candidate.positions[i] if s == STOCK}
                      != {c for s, c in reference.positions[i] if s == STOCK}]
    signal_sessions = sorted(defense)
    next_open = {i: j + 1 for i, j in zip(signal_sessions, signal_sessions[1:])}
    events = []
    for i, (opening, removed) in candidate.veto_signals.items():
        for code in removed:
            # Count an effective decision only when the vetoed stock actually differs
            # in the signed E4M comparison before the next scheduled selection.
            impact = [days[j] for j in range(max(first, opening), min(next_open.get(i, end), end))
                      if reference.positions[j].get((STOCK, code), 0) > candidate.positions[j].get((STOCK, code), 0)]
            if impact:
                events.append(dict(signal=days[i], opening=days[opening], code=names[STOCK][code],
                                   first_difference=impact[0], last_difference=impact[-1], sessions=len(impact)))

    windows_by_model = {key: book_window(books[key], days, study.SPANS["OOS"]) for key in (N1, "E4M")}

    def contribution(audit, key):
        delta = audit.pnl[end - 1].copy()
        delta.subtract(audit.pnl[first - 1])
        return {asset: 100. * value / windows_by_model[key]["initial"] for asset, value in delta.items()}

    a, b = contribution(candidate, N1), contribution(reference, "E4M")
    rows = [dict(code=names[asset[0]][asset[1]] if asset is not None else "税与现金利息",
                 asset="stock" if asset is not None and asset[0] == STOCK else "etf" if asset is not None else "account",
                 delta_pp=a.get(asset, 0.) - b.get(asset, 0.)) for asset in a.keys() | b.keys()]
    contributions = sorted((row for row in rows if row["delta_pp"]), key=lambda r: (-abs(r["delta_pp"]), r["code"]))
    gap = float(sum(row["delta_pp"] for row in contributions))
    reference_oos = windows_by_model["E4M"]
    candidate_oos = windows_by_model[N1]

    def growth(book):
        return float(book["nav"][-1] / book["initial"] - 1)

    if not np.isclose(gap, 100 * (growth(candidate_oos) - growth(reference_oos)), rtol=0, atol=1e-10):
        raise ValueError("N1 contributions do not sum to the OOS net return difference")
    day_index = {day: i for i, day in enumerate(days)}
    code_index = {code: j for j, code in enumerate(names[STOCK])}
    for event in events:
        i, c = day_index[event["signal"]], code_index[event["code"]]
        restore = n1_defense | {i: tuple(k for k in defense[i] if k == c or k in screened[i])}
        replay = defense_replay(market, span, capital, settings, BASE, restore, attack, industries)
        event["gap_change_without_veto_pp"] = 100 * (growth(book_window(replay, days, study.SPANS["OOS"]))
                                                     - growth(candidate_oos))
    events.sort(key=lambda e: (-abs(e["gap_change_without_veto_pp"]), e["signal"], e["code"]))
    return dict(first=days[first], last=days[end-1], sessions=end-first,
                days_with_share_differences=[days[i] for i in holdings],
                days_with_different_stock_names=[days[i] for i in stock_holdings],
                selected_vetoes=sum(len(codes) for i, (opening, codes) in candidate.veto_signals.items()
                                    if opening < end and next_open.get(i, end) > first),
                effective_oos_vetoes=events, contribution_pp=contributions, net_gap_pp=gap)


def veto_disclosures(lake, evidence):
    events = evidence["effective_oos_vetoes"]
    if not events:
        return []
    partitions = (lake / NATIVE / HOLDERS / "slices/*.parquet").as_posix()
    with connect() as db:
        rows = db.execute(f"""
            WITH decisions AS (SELECT unnest(?::DATE[]) AS signal, unnest(?::VARCHAR[]) AS code)
            SELECT DISTINCT d.signal, d.code, h.ann_date
            FROM decisions d JOIN read_parquet({literal(partitions)}, hive_partitioning=false) h ON d.code = h.ts_code
            WHERE h.in_de = 'DE' AND h.change_ratio > 0
              AND h.ann_date < d.signal AND h.ann_date >= d.signal - INTERVAL 90 DAY
            ORDER BY d.signal, d.code, h.ann_date
        """, [[row["signal"] for row in events], [row["code"] for row in events]]).fetchall()
    by_decision = {}
    for signal, code, announced in rows:
        by_decision.setdefault((signal.isoformat(), code), []).append(announced.isoformat())
    for row in events:
        row["ann_dates"] = by_decision[row["signal"], row["code"]]
    return [{"code": code, "ann_date": announced} for code, announced in
            sorted({(code, announced.isoformat()) for _, code, announced in rows})]


def local_input_gaps(lake):
    gaps = {}
    for name in study.SOURCES:
        relative = NATIVE / name / "coverage.json"
        signed = load(lake / relative)
        if not (study.LAKE / relative).is_file():
            gaps[relative.as_posix()] = sum(not (study.LAKE / NATIVE / name / "slices" / (part["key"] + ".parquet")).is_file()
                                           for part in signed["partitions"])
    return gaps


def verify_replay(result, original):
    for family, count in FAMILIES.items():
        expected = original["paired_oos"][family]
        actual = result["paired_oos"][family]
        if len(actual) != count or result["multiple_testing"][family]["tested"] != dict.fromkeys(METRICS, count):
            raise ValueError(f"The effective {family} family size differs from PR #33")
        for current, old in zip(actual, expected, strict=True):
            fields = ("key", "capital", "sessions", "block_sessions")
            if (any(current[k] != old[k] for k in fields) or
                    any(not np.isclose(current[m]["delta"], old[m]["delta"], rtol=0, atol=1e-11) for m in METRICS)):
                raise ValueError(f"The paired replay differs from PR #33: {family} {old['capital']} {old['key']}")
    for capital, models in result["arena"].items():
        for name, periods in models.items():
            for period in study.SPANS:
                old = original["arena"][capital][name][period]
                if any(periods[period][field] != old[field] for field in ("nav_end_rmb", "first", "last", "sessions")):
                    raise ValueError(f"The NAV or coverage differs from PR #33: {capital} {name}/{period}")


def write_results(out, result, attribution, locked, before, lake):
    out.mkdir(parents=True, exist_ok=False)
    with (out / "paired_oos.csv").open("x", newline="", encoding="utf-8") as stream:
        fields = ("family", "capital", "key", "seed", "sessions", "block_sessions", "draws", "metric",
                  "delta", "exceedances", "p_upper", "holm_p", "mc_se")
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for family, rows in result["paired_oos"].items():
            for j, row in enumerate(rows):
                for metric in METRICS:
                    values = {k: row[k] for k in ("capital", "key", "sessions", "block_sessions", "draws")}
                    writer.writerow(dict(values, family=family, metric=metric, seed=25001 + j % (FAMILIES[family] // 2), **row[metric]))
    attribution["disclosure_batches"] = veto_disclosures(lake, attribution)
    gaps = local_input_gaps(lake)
    dump(out / "n1_attribution.json", attribution)
    dump(out / "verdict.json", dict(protocol=locked["protocol"] | {"significance": study.PROTOCOL["significance"]},
         ridge_alpha=locked["ridge"]["alpha"], compiled_manifests=locked["source_sha256"],
         native_receipts={name: row["coverage_sha256"] for name, row in locked["native_coverage"].items()},
         signal_universe_sha256=digest(lake / SIGNAL_UNIVERSE), missing_primary_receipts=gaps,
         native_sample_counts=result["native_sample_counts"], signed_archive_sha256=before,
         multiple_testing=result["multiple_testing"], verdict=result["verdict"], market_http_requests=0))
    (out / "report.md").write_text(render(result, attribution, gaps), encoding="utf-8", newline="\n")


def render(result, evidence, gaps):
    lines = ["# PR #33 同历史口径高分辨率复核", "",
             f"OOS 实际覆盖 {evidence['first']} 至 {evidence['last']}，共 {evidence['sessions']} 个交易日。",
             "沿用 45 万元和 200 万元资金档、N1–N5、原对照和逐比较种子。从 2016-01-04 连续回放至窗口末。",
             "两套原生数据的覆盖回执、全部分片和三套编译面板通过哈希核验。各账本的窗口末净值与原签发逐分一致，配对效应也逐项核验。",
             "", "## 完整家族置换检验", "",
             "每个比较使用 49,999 次单侧配对交换。交换单位为 20 会话块，保留末尾不足一块的会话。单个比较的种子为 25001 加上该资金档内的家族顺序（从零开始）。",
             "原始 p 为 `(1+b)/(N+1)`。两档资金合并后对每个家族的净收益与 Calmar 分别做 Holm 校正。原始 p 的 Monte Carlo 标准误采用 `sqrt(N*p*(1-p))/(N+1)`。",
             "", "| 家族 | 有效比较数（每指标） | 原净收益 Holm 最小分辨率 | 新 Holm 最小分辨率 | 净收益 Holm < 0.05 | Calmar Holm < 0.05 |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for family, count in FAMILIES.items():
        rows = result["paired_oos"][family]
        significant = [sum(r[m]["holm_p"] < study.SIGNIFICANCE_ALPHA and r[m]["delta"] > 0 for r in rows) for m in METRICS]
        lines.append(f"| {family} | {count} | {count/201:.6f} | {count/50000:.6f} | {significant[0]} | {significant[1]} |")
    for family in FAMILIES:
        passing = [f"{r['capital']:,} 元 {r['key']}（{label} Holm p={r[m]['holm_p']:.6f}）"
                   for r in result["paired_oos"][family] for m, label in (("net", "净收益"), ("calmar", "Calmar"))
                   if r[m]["holm_p"] < study.SIGNIFICANCE_ALPHA and r[m]["delta"] > 0]
        if passing:
            lines += ["", f"{family} 通过阈值的正效应", "", *(f"- {item}" for item in passing)]
    lines += ["", "[逐项原始 p、Holm p 和 Monte Carlo 标准误](paired_oos.csv)", "",
              "## 45 万档 N1 股东减持否决 vs E4M", "",
              "| 指标 | 效应 | 原始 p | Holm p | Monte Carlo 标准误 |",
              "| --- | ---: | ---: | ---: | ---: |"]
    n1 = next(r for r in result["paired_oos"]["NATIVE"] if r["capital"] == 450_000 and r["key"] == f"{N1} vs E4M")
    for metric, label in (("net", "净收益差（百分点）"), ("calmar", "Calmar 差")):
        row = n1[metric]
        scale = 100 if metric == "net" else 1
        lines.append(f"| {label} | {row['delta']*scale:.6f} | {row['p_upper']:.6f} | {row['holm_p']:.6f} | {row['mc_se']:.6f} |")
    lines += ["", f"收盘实际股数不同的交易日有 {len(evidence['days_with_share_differences'])} 个，股票名单不同的交易日有 "
              f"{len(evidence['days_with_different_stock_names'])} 个。OOS 信号产生 {evidence['selected_vetoes']} 次目标否决，"
              f"其中 {len(evidence['effective_oos_vetoes'])} 次在下次选股前对应 E4M 实际持有更多被否决股。"
              f"一次按一个信号和一只股票计，涉及 {len(evidence['disclosure_batches'])} 个减持公告批次（按股票和公告日去重）。", ""]
    stock_rows = [r for r in evidence["contribution_pp"] if r["asset"] == "stock"]
    if stock_rows:
        top = stock_rows[0]
        share = abs(top["delta_pp"]) / sum(abs(r["delta_pp"]) for r in evidence["contribution_pp"])
        lines += [f"逐标的盈亏按各账本 OOS 初值折算，连同税与现金利息可加总到净收益差。"
                  f"绝对贡献最大的股票为 {top['code']}，贡献 {top['delta_pp']:+.4f} 个百分点，"
                  f"占全部绝对贡献的 {share:.1%}。", ""]
        if evidence["net_gap_pp"] > 0:
            best = max(stock_rows, key=lambda row: row["delta_pp"])
            lines += [f"最大正贡献股票 {best['code']} 贡献 {best['delta_pp']:+.4f} 个百分点，"
                      f"相当于净收益优势的 {best['delta_pp']/evidence['net_gap_pp']:.1%}。", ""]
    events = evidence["effective_oos_vetoes"]
    if events:
        top = events[0]
        lines += [f"逐次恢复被否决标的的候选资格并回放，其余信号沿用登记规则。最大单次影响为 {top['signal']} 的 "
                  f"{top['code']}，取消该次否决使 N1 相对 E4M 的收益差变动 {top['gap_change_without_veto_pp']:+.4f} 个百分点。"
                  "逐次恢复结果反映单个信号的敏感性，事件效应可能交互。", ""]
        if evidence["net_gap_pp"] > 0:
            erosion = max(0., *(-row["gap_change_without_veto_pp"] for row in events)) / evidence["net_gap_pp"]
            lines += [f"单次恢复至多消去原净收益优势的 {erosion:.1%}。", ""]
    if gaps:
        lines += ["## 输入覆盖", "", "主工作区缺失以下签发输入。此次从保全副本读取对应回执及完整分片。", ""]
        for receipt, missing in gaps.items():
            lines.append(f"- `data/lake/{receipt}`，同目录 `slices/` 缺少 {missing} 个签发分片。")
        lines.append("")
    lines += ["[持仓差异交易日、单次否决敏感性与逐标的归因](n1_attribution.json)", "",
              "本次结果用于复核同一历史样本下的统计分辨率。", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lake", type=Path, default=study.LAKE, help="Lake directory containing the signed PR #33 native data")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    out, lake = args.out.resolve(), args.lake.resolve()
    if out.exists() or out.is_relative_to(SIGNED) or SIGNED.is_relative_to(out):
        parser.error("Choose a new output directory separate from the original PR #33 publication")
    require_runtime_guard()
    protected = study.protected_paths()
    with forbid_http() as audit, TemporaryDirectory(prefix="phase25-pr33-") as scratch:
        paths, days = signed_inputs(study.ROOT)
        lock, original, before = load_signed_study(lake, paths)
        attribution = {}

        def observe(capital, books, context, frames):
            if capital == 450_000:
                print("Reconciling N1 positions and replaying the veto decisions", flush=True)
                attribution.update(n1_attribution(capital, books, context, frames))
            print(f"Running {study.PAIRED_DRAWS:,} permutations per paired contrast for {capital:,} RMB", flush=True)

        result, _, _ = study.evaluate(paths, days, lock, True, lake=lake, scratch=Path(scratch),
                                      on_books=observe, families=FAMILIES)
        verify_replay(result, original)
        if audit["market_http_requests"] or before != snapshot(SIGNED) or protected != study.protected_paths():
            raise ValueError("Protected inputs changed or market HTTP was attempted")
    write_results(out, result, attribution, lock, before, lake)
    print(f"Recheck verified and written to {out}", flush=True)


if __name__ == "__main__":
    main()
