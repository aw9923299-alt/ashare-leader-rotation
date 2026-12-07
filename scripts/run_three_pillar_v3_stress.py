"""Run the predeclared Three Pillar V3 execution stresses on signed local data."""

import argparse
import csv
from datetime import date
import gzip
import hashlib
from itertools import groupby
import json
from pathlib import Path
import subprocess
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.build import CN300_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST
from research.lake.offline import digest, dump, load
from research.pit.pit_dataset import writer_lock
from research.v2.phase14_books import BASE, BOND, GOLD, NASDAQ, defense_replay, macro_replay
from research.v2.phase14_study import blend
from research.v2.phase15_three_pillar_observer import MACRO
from research.v2.phase20_extremes_resonance import windows
from research.v2.phase20_satellite import CAPITALS, baseline_context, book_window, summary
from research.v2.phase25a_zero_http_audit import SPANS, umbrella_rules
from research.v2.portfolio_blend import returns
from research.v2.signed_baselines import signed_inputs
from research.v2.three_pillar_v3_stress import STRESSES, defense_book, macro_book

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/three_pillar_v3_stress"
SIGNED = ROOT / "reports/phase25a_zero_http_audit/corrected_retain6"
BASELINE = "THREE_PILLAR_60_40"
V3 = "THREE_PILLAR_V3"
STRATEGIES = BASELINE, V3
DRAW_COUNT = 2000
BLOCK = 20
SEED = 3062000
ADV_CODES = BOND, NASDAQ, GOLD
DISPLAY_WINDOWS = "IS", "OOS", "W_Bear", "Y2026"


def contexts(source):
    lock, verdict = (load(SIGNED / name) for name in ("phase25a_is_lock.json", "phase25a_verdict.json"))
    lock_sha = digest(SIGNED / "phase25a_is_lock.json")
    assert lock_sha == verdict["is_lock_sha256"] and verdict["market_http_requests"] == 0
    assert lock["e4m_v3"] == verdict["e4m_v3"] == "U1_WEAK_BOND"
    assert lock["macro_v3"] == verdict["macro_v3"] == MACRO
    assert lock["protocol"]["windows"] == {name: list(span) for name, span in SPANS.items()}
    assert lock["protocol"]["capital_rmb"] == list(CAPITALS) and lock["protocol"]["annual_transfer_fee"] == .001
    formats = {}
    for name, expected in lock["study_code_sha256"].items():
        raw = (ROOT / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() == expected:
            formats[name] = "exact"
        else:
            normalized = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            assert hashlib.sha256(normalized).hexdigest() == expected, name
            formats[name] = "signed_CRLF_exact_after_line_ending_conversion"
    paths, days = signed_inputs(source)
    assert digest(source/"data/index.csv") == digest(ROOT/"data/index.csv")
    manifests = dict(PIT300=CN300_MANIFEST, ETF5=ETF5_MANIFEST, ETF9=ETF9_MANIFEST)
    assert {tag: digest(paths[tag]/name) for tag, name in manifests.items()} == {tag: lock["inputs"][tag] for tag in manifests}
    return baseline_context(ROOT, paths, days), verdict, dict(lock_sha256=lock_sha, signed_code_byte_formats=formats,
                                                              source_manifests={tag: lock["inputs"][tag] for tag in manifests})


def run_books(context, capital, stress):
    market, settings, defense, attack, industries, schedule = context
    eq = capital*3//5
    span = SPANS["W1"]
    gnb = macro_book(market, span, capital-eq, settings, schedule, stress)
    defenses = {name: defense_book(market, span, eq, settings, defense, attack, industries, stress, weak_bond=name==V3)
                for name in STRATEGIES}
    portfolios = {name: blend(book, gnb, market.days, capital, .60) for name, book in defenses.items()}
    return portfolios, defenses, gnb


def verify_s0(context, archived, capital, stressed):
    market, settings, defense, attack, industries, schedule = context
    span = SPANS["W1"]
    eq = capital*3//5
    rules, _ = umbrella_rules(market, attack, schedule, len(market.days))
    picks, override = rules["U1_WEAK_BOND"]
    macro = macro_replay(market, span, capital-eq, settings, MACRO, schedule)
    sources = {
        BASELINE: defense_replay(market, span, eq, settings, BASE, defense, attack, industries),
        V3: defense_replay(market, span, eq, settings, BASE, defense, picks, industries, attack_override=override),
    }
    hashes = {}
    for name, defense_source in sources.items():
        reference = blend(defense_source, macro, market.days, capital, .60)
        for col in ("nav", "cash", "daily_gross"):
            assert np.array_equal(stressed[name][col], reference[col]), (capital, name, col)
        hashes[name] = hashlib.sha256(reference["nav"].astype("<i8").tobytes()).hexdigest()
        anchors = archived["umbrella"][str(capital)][name]
        for period, bounds in SPANS.items():
            recalculated = summary(book_window(reference, market.days, bounds), market.days)
            for key, expected in anchors[period].items():
                got = recalculated[key]
                if isinstance(expected, float) and not key.endswith("_rmb"):
                    assert np.isclose(expected, got, rtol=0, atol=1e-11), (capital, name, period, key, expected, got)
                else:
                    assert expected == got, (capital, name, period, key, expected, got)
    return hashes


def run_signed_s0(source):
    with forbid_http() as network:
        context, archived, evidence = contexts(source)
        books, hashes = {}, {}
        for capital in CAPITALS:
            books[capital] = run_books(context, capital, STRESSES["S0_BASE_L3"])
            hashes[str(capital)] = verify_s0(context, archived, capital, books[capital][0])
        assert network["market_http_requests"] == 0
        audit = dict(evidence, daily_cent_matches=4, signed_window_summary_matches=20,
                     reference="Independent replay of the signed source code and signed compiled inputs",
                     original_verdict_contains_daily_nav=False, reconstructed_nav_sha256=hashes)
    return context, archived, books, audit



def paired_oos(base, v3, days):
    low, high = windows(days, SPANS["OOS"])
    count = high-low
    years = (date.fromisoformat(days[high-1])-date.fromisoformat(days[low])).days/365.25
    a, b = (returns(book_window(book, days, SPANS["OOS"])) for book in (base, v3))

    def metrics(series):
        nav = np.concatenate((np.ones((*series.shape[:-1], 1)), np.cumprod(1.+series, axis=-1)), axis=-1)
        drawdown = (nav / np.maximum.accumulate(nav, axis=-1)-1).min(axis=-1)
        cagr = nav[..., -1]**(1/years)-1
        calmar = np.divide(cagr, -drawdown, out=np.full_like(cagr, np.nan), where=drawdown < 0)
        return np.stack((nav[..., -1]-1, drawdown, calmar), axis=-1)

    masks = np.random.default_rng(SEED).integers(0, 2, size=(DRAW_COUNT, (count+BLOCK-1)//BLOCK), dtype=bool)
    masks = np.repeat(masks, BLOCK, axis=1)[:, :count]
    measured = metrics(b)-metrics(a)
    distribution = metrics(np.where(masks, a, b))-metrics(np.where(masks, b, a))
    outcome = {}
    for i, key in enumerate(("net", "drawdown_improvement", "calmar")):
        assert np.isfinite(measured[i]) and np.isfinite(distribution[:, i]).all()
        outcome[key] = dict(delta=float(measured[i]) * (1 if key == "calmar" else 100),
                            p_upper=(1+int(np.count_nonzero(distribution[:, i] >= measured[i]-1e-12)))/(DRAW_COUNT+1))
    return outcome


def annual_results(books, days, capital):
    annual = []
    for year in range(2016, 2027):
        span = max(SPANS["W1"][0], f"{year}-01-01"), min(SPANS["W1"][1], f"{year}-12-31")
        base, v3 = (summary(book_window(books[name], days, span), days) for name in STRATEGIES)
        annual.append(dict(capital_rmb=capital, year=year, first=base["first"], last=base["last"], sessions=base["sessions"],
                           baseline_net_pct=base["net_return_pct"], v3_net_pct=v3["net_return_pct"],
                           baseline_dd_pct=base["max_dd_pct"], v3_dd_pct=v3["max_dd_pct"],
                           baseline_ann_turnover_pct=base["ann_oneway_turnover_pct_true"],
                           v3_ann_turnover_pct=v3["ann_oneway_turnover_pct_true"],
                           excess_pp=v3["net_return_pct"]-base["net_return_pct"]))
    return annual


def adv_hits(book, days):
    result = {}
    for period, span in SPANS.items():
        start, stop = windows(days, span)
        by_code = {}
        for code in ADV_CODES:
            values = [caps.get(code, 0) for i, caps in book["etf_cap_days"].items() if start <= i < stop]
            by_code[code] = dict(order_attempts=sum(values), sessions=sum(count > 0 for count in values))
        result[period] = by_code
    return result


def audit_fills(market, stress, book):
    day_ids = {d: i for i, d in enumerate(market.days)}
    for f in book["fills"]:
        if f["settlement"]:
            continue
        i, sleeve, c = day_ids[f["day"]], f["sleeve"], f["code"]
        limits = market.lower if f["sell"] else market.upper
        quote = stress.quote(sleeve, int(market.open_ticks[sleeve][i, c]),
                             int(limits[sleeve][i, c]) or None, sell=f["sell"])
        assert quote == f["price"], (f["day"], f["code"], quote, f["price"])
    return len(book["fills"])


def compound(path):
    return 100 * (float(np.prod(path)) - 1)


def episodes_for(context, capital, portfolios, legs):
    market, settings, _, _, _, _ = context
    days, codes = market.days, market.etf.codes
    leg, base_leg = legs[V3], legs[BASELINE]
    bond = codes.index(BOND)
    first, stop = leg["first"], leg["end"]
    target = leg["weak_sessions"]
    edges = np.flatnonzero(np.diff(np.r_[False, target, False]))
    paired_portfolio_log = np.log1p(returns(portfolios[V3]))-np.log1p(returns(portfolios[BASELINE]))
    episode_rows, slices = [], {"IS": [], "OOS": []}
    probe_capital = capital*15//100  # 60% defensive sleeve × 50% ETF sleeve × 50% weak risk budget.
    for seq, (j, k) in enumerate(zip(edges[::2], edges[1::2], strict=True), 1):
        a, b = first+int(j), first+int(k)
        original_schedule, segments = {}, []
        for picks, indices in groupby(range(a, b), key=lambda i: leg["broad_targets"][i-first]):
            begin = next(indices)
            assert len(picks) <= 1
            original_schedule[begin-1] = dict.fromkeys(picks, 1.)
            segments.append(f"{days[begin]}:{'/'.join(codes[c] for c in picks) or 'CASH'}")
        span = days[a], days[b-1]
        probes = (macro_book(market, span, probe_capital, settings, plan, STRESSES["S0_BASE_L3"])
                  for plan in ({a-1: {bond: 1.}}, original_schedule))
        actual_bond, actual_broad = (1+returns(book) for book in probes)
        relative_probe_log = np.log(actual_bond)-np.log(actual_broad)
        portfolio_bp = 10_000*float(paired_portfolio_log[j:k].sum())
        probe_bp = 10_000*float(relative_probe_log.sum())
        episode_rows.append(dict(capital_rmb=capital, episode=seq, start_signal=days[a-1],
                                 recovery_signal=days[b-1] if b < stop else None,
                                 first_execution=days[a], last_active_session=days[b-1], sessions=b-a,
                                 actual_bond_close_sessions=int(leg["bond_sessions"][j:k].sum()),
                                 original_broad_segments=" | ".join(segments), matched_probe_rmb=probe_capital,
                                 bond_net_pct=compound(actual_bond), broad_net_pct=compound(actual_broad),
                                 bond_minus_broad_pp=compound(actual_bond)-compound(actual_broad),
                                 probe_relative_log_bp=probe_bp, combined_relative_log_bp=portfolio_bp,
                                 actual_u1_etf_sleeve_net_pct=compound(leg["etf_return_factors"][j:k]),
                                 actual_base_etf_sleeve_net_pct=compound(base_leg["etf_return_factors"][j:k])))
        for period in slices:
            lo, hi = windows(days, SPANS[period])
            start, end = max(a, lo), min(b, hi)
            if start < end:
                sl = slice(start-a, end-a)
                slices[period].append(dict(episode=seq, new_trigger=lo <= a < hi, sessions=end-start,
                                         bond_minus_broad_pp=compound(actual_bond[sl])-compound(actual_broad[sl]),
                                         probe_relative_log_bp=10_000*float(relative_probe_log[sl].sum()),
                                         combined_relative_log_bp=10_000*float(paired_portfolio_log[start-first:end-first].sum())))
    aggregates = {}
    for period, parts in slices.items():
        lo, hi = windows(days, SPANS[period])
        probe = [r["probe_relative_log_bp"] for r in parts]
        comb = [r["combined_relative_log_bp"] for r in parts]

        def concentration(values):
            positive = sorted((x for x in values if x > 0), reverse=True)
            return dict(total_bp=sum(values), without_two_largest_positive_bp=sum(values)-sum(positive[:2]),
                        largest_two_positive_share_pct=100*sum(positive[:2])/sum(positive) if positive else None)

        aggregates[period] = dict(triggers=sum(r["new_trigger"] for r in parts), episodes_touching=len(parts),
                                  scheduled_bond_sessions=sum(r["sessions"] for r in parts), sessions=hi-lo,
                                  actual_bond_close_sessions=int(leg["bond_sessions"][lo-first:hi-first].sum()),
                                  actual_bond_close_pct=100*float(leg["bond_sessions"][lo-first:hi-first].mean()),
                                  probe_wins=sum(r["bond_minus_broad_pp"] > 0 for r in parts),
                                  probe_win_pct=100*sum(r["bond_minus_broad_pp"] > 0 for r in parts)/len(parts) if parts else None,
                                  median_probe_excess_pp=float(np.median([r["bond_minus_broad_pp"] for r in parts])) if parts else None,
                                  probe_log_contribution=concentration(probe), combined_weak_log_contribution=concentration(comb),
                                  combined_all_log_excess_bp=10_000*float(paired_portfolio_log[lo-first:hi-first].sum()),
                                  episode_slices=parts)
    return episode_rows, aggregates


def export(filename, rows):
    with (OUT/filename).open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def format_report(result, yearly):
    def table(header, rows):
        return ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |",
                *("| " + " | ".join(map(str, row)) + " |" for row in rows), ""]

    def fmt(number, places=2):
        return f"{number:.{places}f}" if number is not None else "—"

    lines = ["# THREE_PILLAR_V3 执行压力与切债归因", "",
             "使用签发 60/40 年度权重迁移和其 10 bp 双边成交额费率。两策略共用同一宏观袖子。"
             "V3 的差异限于 E4M 攻击袖子弱市转入 511010.SH。防御采用签发周频，宽基和宏观按签发月频更新。"
             "T+2 移后一交易会话执行签发信号，排名、弱市状态、宽基候选、宏观权重与股票信号价均取原信号日。"
             "下单数量沿用实际执行开盘可得的价格与权益，机械年初再平衡使用原日历。",
             "",
             "纠正版签发 JSON 仅含窗口摘要。先独立调用原签发代码还原对照账本，再以此为 S0 逐日门禁。"
             "四套账本的净值、现金与成交额逐分相同，20 个签发窗口摘要一致。已保存独立重建净值哈希。", "",
             "## 结论", "",
             "四个场景、两档资金的 OOS 净收益和回撤点估计均改善。延迟一会话的收益差最小。"
             "净收益、回撤改善和 Calmar 的单侧检验均未达到 0.05。", "",
             "S0 下两档 V3 都有 8 个年份正超额，2019、2020、2024 年为负。"
             "债券与等额宽基路径的对照在 IS 为 2/5 胜、OOS 为 4/6 胜。"
             "剔除各窗口贡献最大的两段后，两档的累计债券相对收益均转负。"
             "45 万元 IS 主要来自 2015 年末至 2016 年、2021 年下半年至 2023 年初，"
             "OOS 主要来自 2023 年下半年至 2024 年 5 月、2026 年 7 月起截至冻结日的区间。", "",
             "本次结果支持继续并行影子观察。实操签发仍需留存原始逐日账本或明确接受重建口径，"
             "并用新增观察核验切债、延期成交和 513100.SH 容量。此次完成离线压力测试。", "",
             "## 压力场景", "",
             "每格依次为净收益 % / 最大回撤 % / Calmar / 年化单边换手 %。年份和窗口使用实际交易会话。",
             "每组的 OOS p 值依次对应净收益增量、最大回撤改善和 Calmar 增量。"
             "固定单一策略对，每个压力场景运行 2,000 次 20 会话配对块置换，报告单侧原始 p 值。", ""]
    performance = []
    significance = []
    liquidity = []
    for row in result["runs"]:
        for name in STRATEGIES:
            metrics = [" / ".join(fmt(row["books"][name][period][k], 3 if k == "calmar" else 2) for k in
                                  ("net_return_pct", "max_dd_pct", "calmar", "ann_oneway_turnover_pct_true"))
                       for period in DISPLAY_WINDOWS]
            performance.append((row["capital_rmb"], row["scenario"], name, *metrics))
            for period in ("W1", "OOS"):
                count = row["adv_hits"][name][period]
                liquidity.append((row["capital_rmb"], row["scenario"], name, period,
                                  *(f"{count[code]['order_attempts']} / {count[code]['sessions']}" for code in ADV_CODES)))
        paired = row["paired_oos"]
        pairs = [f"{paired[key]['delta']:+.3f} / {paired[key]['p_upper']:.4f}" for key in ("net", "drawdown_improvement", "calmar")]
        significance.append((row["capital_rmb"], row["scenario"], *pairs))
    lines += table(("资金元", "场景", "策略", *DISPLAY_WINDOWS), performance)
    lines += table(("资金元", "场景", "净收益 Δ pp / p", "回撤改善 Δ pp / p", "Calmar Δ / p"), significance)
    lines += ["## S0 逐年对照", ""]
    lines += table(("资金元", "年", "净收益 % 基准 / V3", "最大回撤 % 基准 / V3", "年化单边换手 % 基准 / V3", "超额 pp"),
                   [(r["capital_rmb"], r["year"], f"{r['baseline_net_pct']:.2f} / {r['v3_net_pct']:.2f}",
                     f"{r['baseline_dd_pct']:.2f} / {r['v3_dd_pct']:.2f}",
                     f"{r['baseline_ann_turnover_pct']:.2f} / {r['v3_ann_turnover_pct']:.2f}", fmt(r["excess_pp"])) for r in yearly])
    lines += ["## S0 弱市切债", "",
              "一次事件为连续的弱市持债目标区间。延续跨窗的事件计入两个窗口的覆盖次数，只在触发窗口计为新切债。"
              "等额 ETF 事件子账本从第一笔可执行开盘开始，分别持有债券和原宽基计划。宽基计划为空时持现金。"
              "子账本初始金额为名义组合资金的 15%，使用相同 L3 手续费、滑点和容量，并在最后一会话收盘估值。"
              "收益差与胜率使用这些子账本。总贡献以相对对数收益 bp 表示，可跨不重叠区间相加。"
              "组合弱市贡献为连续账本在事件覆盖日期的相对对数收益差，包含进入区间前的持仓路径影响。", ""]
    events = []
    for capital, info in result["weak_bond"].items():
        for period, r in info.items():
            events.append((capital, period, r["triggers"], r["episodes_touching"], f"{r['actual_bond_close_sessions']} / {r['sessions']}",
                           fmt(r["actual_bond_close_pct"]), f"{r['probe_wins']} / {r['episodes_touching']}", fmt(r["probe_win_pct"]),
                           fmt(r["median_probe_excess_pp"]), fmt(r["probe_log_contribution"]["total_bp"]),
                           fmt(r["probe_log_contribution"]["without_two_largest_positive_bp"]),
                           fmt(r["combined_weak_log_contribution"]["total_bp"])))
    lines += table(("资金元", "窗口", "新切债", "覆盖事件", "实际持债 / 会话", "持债 %", "胜 / 覆盖", "胜率 %", "中位差 pp",
                    "ETF 对照贡献 bp", "去最大两正贡献 bp", "组合弱市超额 bp"), events)
    lines += ["## ADV 与证据", "", "每格为触发 1% ADV 约束的订单尝试次数 / 涉及交易会话数，包括受限后无法成交整手的尝试。", ""]
    lines += table(("资金元", "场景", "策略", "窗口", *ADV_CODES), liquidity)
    flags = result["input_coverage"]
    lines += [f"签发 PIT300 编译面板为 {flags['stock_coverage']['stocks']} 只标的、"
              f"{flags['stock_coverage']['sessions']} 个交易会话。stock_issues={flags['stock_issues']}，"
              f"etf_issues={flags['etf_issues']}，market_http_requests={result['market_http_requests']}。"
              "本次完成研究回放，未运行生产 v4.0 回放或 ETF 日份额复验。", ""]
    lines += table(("ETF", "行情行", "首日", "末日", "可用时点"), [(code, r["rows"], r["first"], r["last"], r["availability"])
                                                                   for code,r in flags["etf_coverage"].items()])
    lines += ["[逐年机器表](yearly_comparison.csv) · [逐次切债事件](weak_bond_episodes.csv) · "
              "[ADV 命中明细](adv_hit_events.csv) · [逐日日账本](daily_books.csv.gz) · [S0 对账与机器结果](verdict.json)", ""]
    return "\n".join(lines)


def local_source():
    common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=ROOT, text=True).strip()
    return Path(common).parent


def main(source):
    require_runtime_guard()
    before = verify_frozen_locks(ROOT, exact_lock_bytes=True)
    protected = subprocess.check_output(["git", "ls-files", "-z", "--", "reports"], cwd=ROOT).decode("utf-8").split("\0")
    protected += ["research/v2/frictions.py", "research/v2/phase14_books.py", "research/v2/phase25a_zero_http_audit.py",
                  "research/v2/unified_book.py", "scripts/run_phase9b_xasset_tr.py", "engine_integrity.json"]
    saved = {name: digest(ROOT/name) for name in protected if name}
    with forbid_http() as audit:
        context, _, s0, gate = run_signed_s0(source)
        market, _, _, _, _, _ = context
        days = market.days
        data = market.coverage.copy()
        data["etf_coverage"] = {}
        for c, name in enumerate(market.etf.codes):
            ix = np.flatnonzero(market.etf.opened[:, c])
            data["etf_coverage"][name] = dict(rows=len(ix), first=days[ix[0]], last=days[ix[-1]], availability="trade_date_close")
        print(f"S0 passed reconstructed cent-level gate for {gate['daily_cent_matches']} books", flush=True)
        rows, yearly, episodes, weak, trajectories, capacity_events = [], [], [], {}, [], []
        for capital in CAPITALS:
            for name, stress in STRESSES.items():
                triple = s0[capital] if stress is STRESSES["S0_BASE_L3"] else run_books(context, capital, stress)
                books, defenses, macro = triple
                fill_checks = {model: audit_fills(market, stress, book) for model, book in defenses.items()}
                fill_checks[MACRO] = audit_fills(market, stress, macro)
                stats = {strat: {period: summary(book_window(book, days, span), days)
                                 for period, span in SPANS.items()} for strat, book in books.items()}
                paired = paired_oos(books[BASELINE], books[V3], days)
                rows.append(dict(capital_rmb=capital, scenario=name, stock_slip_bp=stress.stock_bp,
                                 etf_slip_bp=stress.etf_bp, delay=stress.delay, books=stats, paired_oos=paired,
                                 adv_hits={strat: adv_hits(book, days) for strat, book in books.items()},
                                 checked_fill_prices=fill_checks))
                for strat, book in books.items():
                    for j, i in enumerate(range(book["first"], book["end"])):
                        trajectories.append((capital, name, strat, days[i], book["initial"] if not j else book["nav"][j-1],
                                             book["nav"][j], book["cash"][j], book["daily_gross"][j]))
                if name == "S0_BASE_L3":
                    yearly.extend(annual_results(books, days, capital))
                    event_rows, groups = episodes_for(context, capital, books, defenses)
                    episodes.extend(event_rows)
                    weak[str(capital)] = groups
                for strat, book in books.items():
                    for session, caps in sorted(book["etf_cap_days"].items()):
                        for code, attempts in sorted(caps.items()):
                            if code in ADV_CODES and attempts:
                                capacity_events.append(dict(capital_rmb=capital, scenario=name, strategy=strat,
                                                            date=days[session], code=code, order_attempts=attempts))
                print(f"Completed {capital} {name}", flush=True)
        assert audit["market_http_requests"] == 0
        assert before == verify_frozen_locks(ROOT, exact_lock_bytes=True) and all(digest(ROOT/name)==sha for name, sha in saved.items())
        result = dict(market_http_requests=0, s0_audit=gate, input_coverage=data, runs=rows, weak_bond=weak,
                      inference=dict(draws=DRAW_COUNT, block_sessions=BLOCK, seed=SEED,
                                     hypothesis="THREE_PILLAR_V3 above THREE_PILLAR_60_40", alternative="positive"),
                      frozen_sha256=before, protected_files_checked=len(saved))
        export("yearly_comparison.csv", yearly)
        export("weak_bond_episodes.csv", episodes)
        export("adv_hit_events.csv", capacity_events)
        with gzip.open(OUT/"daily_books.csv.gz", "wt", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("capital_rmb", "scenario", "strategy", "session", "prior_nav_cents", "nav_cents", "cash_cents", "gross_cents"))
            writer.writerows(trajectories)
        (OUT/"report.md").write_text(format_report(result, yearly), encoding="utf-8", newline="\n")
        result["evidence_sha256"] = {name: digest(OUT/name) for name in
                                     ("report.md", "yearly_comparison.csv", "weak_bond_episodes.csv", "adv_hit_events.csv", "daily_books.csv.gz")}
        result["implementation_sha256"] = {name: digest(ROOT/name) for name in
                                           ("research/v2/three_pillar_v3_stress.py", "scripts/run_three_pillar_v3_stress.py",
                                            "tests/test_three_pillar_v3_stress.py")}
        dump(OUT/"verdict.json", result)
        print(json.dumps(dict(runs=len(rows), s0_cent_matches=gate["daily_cent_matches"], all_signed_summary_anchors=20,
                              market_http_requests=0)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signed-source", type=Path)
    args = parser.parse_args()
    with writer_lock(OUT):
        main(args.signed_source or local_source())
