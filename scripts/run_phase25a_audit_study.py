"""Audit Phase 20 B4 and a fixed set of bond and calm-trend variants offline."""

import argparse
import json
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from core.publication import writer_lock
from research.lake.build import (CN300_MANIFEST, CN800_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST,
                                 resolve_sources, verify_sources)
from research.lake.catalog import DB_NAME, connect, literal
from research.lake.factors import register_wilder
from research.lake.offline import digest, dump, load
from research.v2.phase14_study import blend
from research.v2.phase15_three_pillar_observer import MACRO
from research.v2.phase20_extremes_resonance import (POOLS, candidate_orders, event_arrays, exit_states,
                                                   prepare_signals, windows)
from research.v2.phase20_satellite import (BOOKS, CAPITALS, baseline_context, baselines, blend_book,
                                          book_window, replay, stock_market, summary)
from research.v2.phase25a_zero_http_audit import (BLOCK, CALM_LOCK, DRAWS, SIGNIFICANCE_ALPHA, SPANS,
                                                 U4_MACRO, UMBRELLAS, adjust_family, benchmark_books,
                                                 calm_diagnostics, calm_features, calm_replay, cash_book,
                                                 load_calm_rules, match_is_cash_weight, paired_effect,
                                                 require_permutation_resolution, summarize_book,
                                                 umbrella_books, umbrella_rules)
from research.v2.signed_baselines import signed_inputs
from research.v2.unified_book import replay as replay_stock

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/phase25a_zero_http_audit"
CALM = "T_CALM_IND_MOM"
CALM_CONTROL = "IND_MOM_UNFILTERED"
PHASE20_LOCK = ROOT / "reports/phase20_lake_and_extremes/phase20_is_lock.json"
PHASE25A_DRAWS = 480
B4_CONTROLS = ("CORE_100", "CORE_80_CASH_20", "IS_VOL_MATCHED_CASH")
CALM_BLENDS = (("DEF50", .50), ("THREE_PILLAR", .70))
PROTOCOL = dict(windows=SPANS, capital_rmb=CAPITALS, annual_transfer_fee=.001, cash_yield=0.,
                b4_cash_weight="IS realized, same executed 80% core sleeve, cent rounding",
                umbrella_candidates=UMBRELLAS, macro_candidates=(MACRO, U4_MACRO),
                selection="mean IS Calmar across both capitals, declaration order in ties",
                block_sessions=BLOCK, correction="Holm within registered candidate family and metric",
                significance_rule="holm_p < significance_alpha")


def preregistered_inference(n_perm):
    sizes = dict(B4=len(POOLS) * len(CAPITALS) * len(BOOKS) * len(B4_CONTROLS),
                 BOND_AND_MACRO=len(CAPITALS) * (len(UMBRELLAS) + 2),
                 CALM=len(CAPITALS) * (1 + len(CALM_BLENDS)))
    for size in sizes.values():
        require_permutation_resolution(size, n_perm, SIGNIFICANCE_ALPHA)
    return dict(paired_draws=n_perm, significance_alpha=SIGNIFICANCE_ALPHA, family_sizes=sizes)


def check_inference_lock(protocol, inference):
    if any(protocol.get(key) != value for key, value in inference.items()):
        raise ValueError("Existing IS lock differs from the registered inference")


def protected_paths():
    fixed = ("deploy/requirements-cloud.txt", "backend/requirements-api.txt", "docker-compose.yml",
             "reports/phase7a_service_shadow/shadow_v7a.sqlite3")
    paths = [*(ROOT / name for name in fixed), CALM_LOCK]
    paths.extend((ROOT / "backend").glob("openapi*.json"))
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in paths} | verify_frozen_locks(ROOT)


def b4_sources(db, paths, pool, span, selection):
    prepare_signals(db, pool, *span)
    market = stock_market(db, ROOT, paths, pool, end=span[1] if span != SPANS["W1"] else None)
    picks = candidate_orders(db)[selection["signal"], selection["selector"]]
    return market, picks, exit_states(db, market.days, market.stock.codes)


def lock_is(db, paths, days, hashes, industries, selection, inference):
    protocol = PROTOCOL | inference | {"calm": load_calm_rules()}
    span = SPANS["IS"]
    ctx = baseline_context(ROOT, paths, days, end=span[1])
    weights = {}
    for pool in POOLS:
        print(f"IS {pool} B4 and cash fit", flush=True)
        market, picks, exits = b4_sources(db, paths, pool, span, selection)
        weights[pool] = {}
        for capital in CAPITALS:
            cores = benchmark_books(ctx, span, capital * 4 // 5)
            satellite = replay(market, span, capital // 5, picks, exits, selection["hold_days"], industries)
            weights[pool][str(capital)] = {
                model: match_is_cash_weight(core, blend_book(core, satellite, days, capital), days)
                for model, core in cores.items()
            }

    print("IS bond fallback selection", flush=True)
    scores = {}
    for capital in CAPITALS:
        e4m, macro = umbrella_books(ctx, span, capital)
        scores[str(capital)] = {key: summary(book, days) for key, book in (e4m | macro).items()}

    def choose(candidates):
        eligible = [key for key in candidates if all(rows[key]["calmar"] is not None for rows in scores.values())]
        if not eligible:
            raise ValueError("No IS candidate has an eligible Calmar in both capital tiers")
        return max(eligible, key=lambda key: np.mean([rows[key]["calmar"] for rows in scores.values()]))

    files = ("research/v2/phase25a_zero_http_audit.py", "scripts/run_phase25a_audit_study.py",
             "research/v2/phase20_satellite.py", "research/v2/phase14_books.py")
    return dict(protocol=json.loads(json.dumps(protocol)), inputs=hashes,
                study_code_sha256={path: digest(ROOT / path) for path in files}, b4=selection,
                cash_controls=weights, umbrella_is=scores, e4m_v3=choose(UMBRELLAS),
                macro_v3=choose((MACRO, U4_MACRO)))


def event_funnel(labels, picks, audit, days, span):
    first, end = windows(days, span)
    b4 = np.ma.filled(labels["b4"], False)
    sessions = labels["session"]
    codes = labels["ts_code"]
    execution_ok = np.ma.filled(labels["executable"], False)
    excess = np.ma.filled(labels["label"], np.nan) - np.ma.filled(labels["benchmark"], np.nan)
    indexes = np.flatnonzero(b4 & (sessions >= first) & (sessions+20 < end))
    stages = {key: [] for key in ("all", "selected_by_industry", "slots", "affordable", "executed")}
    for j in indexes:
        i, code = int(sessions[j]), codes[j]
        stages["all"].append(j)
        if code not in picks.get(i, ()):
            continue
        stages["selected_by_industry"].append(j)
        record = audit.get((i, code), {})
        for stage, flag in (("slots", "slot"), ("affordable", "funded"), ("executed", "executed")):
            if record.get(flag):
                stages[stage].append(j)
    result = {}
    for stage, ix in stages.items():
        cohort = np.asarray(ix, dtype=int)
        observed = excess[cohort[execution_ok[cohort] & np.isfinite(excess[cohort])]]
        result[stage] = dict(events=len(ix), labels=len(observed),
                             mean_20d_excess=float(observed.mean()) if len(observed) else None)
    exits = [audit[int(sessions[j]), codes[j]]["net_exit_return"] for j in stages["executed"]
             if "net_exit_return" in audit[int(sessions[j]), codes[j]]]
    result["exits"] = dict(events=len(exits), right_censored=len(stages["executed"])-len(exits),
                           mean_net_return=float(np.mean(exits)) if exits else None)
    return result


def add_contrast(tests, family, candidate, benchmark, key, days, *, n_perm=DRAWS, m=1, alpha=SIGNIFICANCE_ALPHA):
    reference = book_window(benchmark, days, SPANS["OOS"])
    compared = book_window(candidate, days, SPANS["OOS"])
    test = paired_effect(reference, compared, days, 25001 + len(tests[family]), n_perm=n_perm, m=m, alpha=alpha)
    tests[family].append(dict(key=key, **test))


def evaluate(db, paths, days, lock, industries):
    protocol = lock["protocol"]
    inference = preregistered_inference(protocol["paired_draws"])
    check_inference_lock(protocol, inference)
    if protocol.get("calm") != load_calm_rules():
        raise ValueError("Effective calm configuration differs from the signed protocol lock")
    selection = lock["b4"]
    span = SPANS["W1"]
    signed = baselines(ROOT, paths, days)
    sizes, draws, alpha = protocol["family_sizes"], protocol["paired_draws"], protocol["significance_alpha"]
    tests = {family: [] for family in sizes}
    analyses = {"b4": {}, "funnel": {}, "umbrella": {}, "calm": {}, "inference": inference}

    def contrast(family, candidate, benchmark, key):
        add_contrast(tests, family, candidate, benchmark, key, days, n_perm=draws, m=sizes[family], alpha=alpha)

    for pool in POOLS:
        print(f"W1 {pool} B4 and signed-funnel replay", flush=True)
        market, picks, exits = b4_sources(db, paths, pool, span, selection)
        labels = event_arrays(db, pool, span[1], 20)
        analyses["b4"][pool] = {}
        analyses["funnel"][pool] = {}
        for capital in CAPITALS:
            audit = {}
            standalone = replay(market, span, capital, picks, exits, selection["hold_days"], industries, funnel=audit)
            funnel = event_funnel(labels, picks, audit, days, span)
            funnel["account"] = summary(standalone, days)
            analyses["funnel"][pool][str(capital)] = funnel
            satellite = replay(market, span, capital//5, picks, exits, selection["hold_days"], industries)
            rows = {}
            for name in BOOKS:
                core = signed[name, capital*4//5]
                full = signed[name, capital]
                cash = cash_book(core, capital//5)
                mixed = blend_book(core, satellite, days, capital)
                cash20 = blend_book(core, cash, days, capital)
                controls = {"CORE_100": full, "CORE_80_B4_20": mixed, "CORE_80_CASH_20": cash20}
                fit = lock["cash_controls"][pool][str(capital)][name]
                if fit["status"] == "matched":
                    controls["IS_VOL_MATCHED_CASH"] = blend_book(core, cash, days, capital, core_weight=fit["core_weight"])
                for control in B4_CONTROLS:
                    key = f"{pool}/{capital}/{name}/B4 vs {control}"
                    if control == "IS_VOL_MATCHED_CASH" and fit["status"] != "matched":
                        tests["B4"].append(dict(key=key, draws=0, unavailable=fit["status"],
                                                net=dict(delta=None, p_upper=None), calmar=dict(delta=None, p_upper=None)))
                    else:
                        contrast("B4", mixed, controls[control], key)
                rows[name] = dict(cash_fit=fit, books={key: summarize_book(book, days) for key,book in controls.items()})
            analyses["b4"][pool][str(capital)] = rows
        del labels, market, picks, exits
        db.execute("DROP TABLE phase20_signals")

    print("W1 L3 bond fallbacks and calm-trend replay", flush=True)
    ctx = baseline_context(ROOT, paths, days)
    market, settings, defense, attack, labels, schedule = ctx
    rules = umbrella_rules(market, attack, schedule, len(days))
    features = {filtered: calm_features(market, labels, len(days), filtered=filtered) for filtered in (False, True)}
    macro_references = {UMBRELLAS[3]: UMBRELLAS[0], UMBRELLAS[4]: UMBRELLAS[1]}
    for capital in CAPITALS:
        e4m, macro = umbrella_books(ctx, span, capital, rules=rules)
        e4m_leg, _ = umbrella_books(ctx, span, capital*3//5, selected=lock["e4m_v3"], rules=rules)
        _, macro_leg = umbrella_books(ctx, span, capital-capital*3//5, selected=lock["e4m_v3"], rules=rules)
        mixed = blend(e4m_leg[lock["e4m_v3"]], macro_leg[lock["macro_v3"]], days, capital, .60)
        references = {"E4M_SIGNED": signed["E4M", capital], "THREE_PILLAR_60_40": signed["THREE_PILLAR_60_40", capital]}
        for name, book in e4m.items():
            parent = macro_references.get(name)
            reference = e4m[parent] if parent else references["E4M_SIGNED"]
            contrast("BOND_AND_MACRO", book, reference, f"{capital}/{name} vs {parent or 'E4M_SIGNED'}")
        contrast("BOND_AND_MACRO", macro[U4_MACRO], macro[MACRO], f"{capital}/{U4_MACRO} vs {MACRO}")
        contrast("BOND_AND_MACRO", mixed, references["THREE_PILLAR_60_40"], f"{capital}/THREE_PILLAR_V3")
        analyses["umbrella"][str(capital)] = {name: summarize_book(book, days) for name, book in
                                             (e4m | macro | references | {"THREE_PILLAR_V3": mixed}).items()}

        calm = calm_replay(ctx, span, capital, features[True], filtered=True)
        raw = calm_replay(ctx, span, capital, features[False], filtered=False)
        def50 = replay_stock(market, span, capital//2, type(settings)("DEF50", settings.clock, settings.slip, real=True),
                             defense, {}, {}, detail=True)
        turnover = {day: 0 for day in days}
        for fill in def50["fills"]:
            turnover[fill["day"]] += fill["gross_cents"]
        def50["daily_gross"] = np.asarray([turnover[day] for day in days[def50["first"]:def50["end"]]])
        def50["etf_forecasts"] = {}
        mixed_books = {CALM: calm, CALM_CONTROL: raw}
        contrasts = [(CALM, calm, raw)]
        for name, weight in CALM_BLENDS:
            retained = int(capital*weight)
            base = def50 if name == "DEF50" else benchmark_books(ctx, span, retained)["THREE_PILLAR_60_40"]
            calm_leg = calm_replay(ctx, span, capital-retained, features[True], filtered=True)
            raw_leg = calm_replay(ctx, span, capital-retained, features[False], filtered=False)
            label = f"{name}_{int(weight*100)}_CALM"
            comparison = blend(base, raw_leg, days, capital, weight)
            mixed_books[label] = blend(base, calm_leg, days, capital, weight)
            mixed_books[label + "_UNFILTERED_CONTROL"] = comparison
            contrasts.append((label, mixed_books[label], comparison))
        for label, book, reference in contrasts:
            contrast("CALM", book, reference, f"{capital}/{label}")
        analyses["calm"][str(capital)] = dict(books={key:summarize_book(book,days) for key,book in mixed_books.items()},
            diagnostics={label:{name:calm_diagnostics(book,days,s) for name,s in SPANS.items()}
                         for label,book in ((CALM,calm),(CALM_CONTROL,raw))})
    analyses["multiple_testing"] = {family: adjust_family(rows, m=sizes[family], n_perm=draws, alpha=alpha)
                                    for family, rows in tests.items()}
    analyses["paired_oos"] = tests
    analyses["verdict"] = {}
    for family, rows in tests.items():
        primary = [row for row in rows if family != "B4" or "IS_VOL_MATCHED_CASH" in row["key"]]
        positive = [row["key"] for row in primary if any(
            row[metric]["delta"] is not None and row[metric]["delta"] > 0 for metric in ("net", "calmar"))]
        significant = [row["key"] for row in primary if any(
            row[metric].get("holm_p", 1.) < alpha and row[metric]["delta"] > 0 for metric in ("net", "calmar"))]
        analyses["verdict"][family] = dict(
            positive_net_or_calmar=positive, positive_holm_below_alpha=significant,
            primary_contrasts=len(primary))
    return analyses


def report(result):
    lines = ["# Phase 25A 零请求存量审计", "", "签发样本为 PIT300_ex688 与 9 只 ETF。"
             "PIT800 沿用 Phase 20 的 ±5% 涨跌停 ST 代理，用于敏感性对照。市场请求为 0。",
             "温和趋势与未过滤对照均按签发协议执行 3 个持仓槽和前 6 名留仓。", "",
             f"IS 锁定的 E4M_v3 为 **{result['e4m_v3']}**，跨资产腿为 **{result['macro_v3']}**。",
             "现金零息，混编每年重置，转出与转入各收 10 bp。现金波动率对照复用同一条 80% 资金档实际核心净值，"
             "现金比例仅由 IS 给出。U4 以同一风险资产目标路径的原国债规则为配对对照。",
             "短命交易为实际完整持仓不超过 10 个交易会话。", ""]
    lines += ["## B4 事前现金拟合", "", "| 池 | 资金 | 核心 | 状态 | 现金比例 | B4 IS 年化波动 | 对照 IS 年化波动 |",
              "| --- | ---: | --- | --- | ---: | ---: | ---: |"]
    for pool, cases in result["b4"].items():
        for capital, names in cases.items():
            for name, values in names.items():
                fit = values["cash_fit"]
                stats = [f"{fit[key]:.6%}" if key in fit else "—"
                         for key in ("cash_weight", "target_is_vol", "fitted_is_vol")]
                lines.append(f"| {pool} | {capital} | {name} | {fit['status']} | {' | '.join(stats)} |")
    lines += ["", "## B4 与现金对照", "", "| 池 | 资金 | 核心 | 路径 | 窗口 | 净收益 % | 年化 % | 最大回撤 % | Calmar |",
              "| --- | ---: | --- | --- | --- | ---: | ---: | ---: | ---: |"]

    def row_text(row):
        return " | ".join(f"{row[k]:.4f}" if row[k] is not None else "—"
                          for k in ("net_return_pct", "cagr_pct", "max_dd_pct", "calmar"))

    for pool, cases in result["b4"].items():
        for capital, names in cases.items():
            for name, audit in names.items():
                for label, windows_ in audit["books"].items():
                    lines.extend(f"| {pool} | {capital} | {name} | {label} | {span} | {row_text(row)} |"
                                 for span,row in windows_.items())
    lines += ["", "## B4 执行漏斗（W1）", "",
              "| 池 | 资金 | 层级 | 事件 | 20D 有效标签 | 平均 20D 超额 |",
              "| --- | ---: | --- | ---: | ---: | ---: |"]
    for pool, cases in result["funnel"].items():
        for capital, funnel in cases.items():
            for stage, row in funnel.items():
                if "mean_20d_excess" in row:
                    excess = row["mean_20d_excess"]
                    lines.append(f"| {pool} | {capital} | {stage} | {row['events']} | {row['labels']} | "
                                 + (f"{excess:.2%} |" if excess is not None else "— |"))
            realized = funnel["exits"]["mean_net_return"]
            exit_mean = f"{realized:.2%}" if realized is not None else "—"
            lines.append(f"| {pool} | {capital} | 退出（实际扣费） | {funnel['exits']['events']} | — | {exit_mean} |")
            lines.append(f"| {pool} | {capital} | 账户年化（实际扣费） | — | — | {funnel['account']['cagr_pct']:.2f}% |")
    for title, section in (("国债保护伞与转现金", result["umbrella"]),
                           ("温和趋势独立与混编", {k:v["books"] for k,v in result["calm"].items()})):
        lines += ["", f"## {title}", "", "| 资金 | 路径 | 窗口 | 净收益 % | 年化 % | 最大回撤 % | Calmar |",
                  "| ---: | --- | --- | ---: | ---: | ---: | ---: |"]
        for capital, books in section.items():
            for name, windows_ in books.items():
                lines.extend(f"| {capital} | {name} | {span} | {row_text(row)} |" for span,row in windows_.items())
    lines += ["", "## OOS 配对置换与多重检验", "",
              f"{result['inference']['paired_draws']} 次 {BLOCK} 会话配对块交换，按预注册家族分别校正净收益和 Calmar。"
              f"判定显著要求 Holm p < {result['inference']['significance_alpha']:g}。", "",
              "| 组 | 对照 | 度量 | 增量 | 单侧 p | Holm p |", "| --- | --- | --- | ---: | ---: | ---: |"]
    for family, tests in result["paired_oos"].items():
        for test in tests:
            for metric in ("net", "calmar"):
                values = test[metric]
                rendered = [f"{values[key]:.4f}" if values.get(key) is not None else "—"
                            for key in ("delta", "p_upper", "holm_p")]
                lines.append(f"| {family} | {test['key']} | {metric} | {' | '.join(rendered)} |")
    lines += ["", "## 温和趋势成交诊断", "",
              "| 资金 | 策略 | 窗口 | 入场平均 Bias20 | 短命交易占比 | 最长水下会话 |",
              "| ---: | --- | --- | ---: | ---: | ---: |"]
    for capital, audit in result["calm"].items():
        for name, diagnostics in audit["diagnostics"].items():
            for span, row in diagnostics.items():
                stats = [f"{row[key]:.2%}" if row[key] is not None else "—"
                         for key in ("mean_entry_bias", "short_trade_fraction")]
                lines.append(f"| {capital} | {name} | {span} | {' | '.join(stats)} | {row['longest_underwater_sessions']} |")
    lines += ["", "各窗口的首末日和实际会话数见裁决 JSON。", ""]
    return "\n".join(lines)


def run(out, lake, is_only, audit, *, n_perm=PHASE25A_DRAWS):
    require_runtime_guard()
    lockfile, receipt, marker = out/"phase25a_is_lock.json", out/"phase25a_verdict.json", out/".oos_started"
    if receipt.exists() or marker.exists():
        raise ValueError("OOS was already opened in this output directory")
    inference = preregistered_inference(n_perm)
    if lockfile.exists():
        check_inference_lock(load(lockfile)["protocol"], inference)
    before = protected_paths()
    verified, days = signed_inputs(ROOT)
    paths = resolve_sources(ROOT, pit300=verified["PIT300"])
    verify_sources(ROOT, paths)
    hashes = {key: digest(paths[key] / name) for key,name in
              zip(("PIT300", "PIT800", "ETF5", "ETF9"), (CN300_MANIFEST, CN800_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST))}
    signed_b4 = load(PHASE20_LOCK)
    if signed_b4["inputs"] != hashes or signed_b4["train"] != list(SPANS["IS"]):
        raise ValueError("Phase 20 B4 lock does not match the admitted sources")
    out.mkdir(parents=True, exist_ok=True)
    scratch = ROOT / "data/lake/phase25a_tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with connect(lake/DB_NAME, read_only=True) as db:
        db.execute("SET temp_directory=" + literal(str(scratch)))
        if dict(db.execute("SELECT source, manifest_sha256 FROM lake_metadata").fetchall()) != hashes:
            raise ValueError("Lake manifests do not match the signed Phase 20 data")
        register_wilder(db)
        industries = dict(db.execute("SELECT ts_code, industry FROM v_cn_equity_instruments").fetchall())
        lock = lock_is(db, paths, days, hashes, industries, signed_b4["selection"], inference)
        with writer_lock(out):
            if receipt.exists() or marker.exists():
                raise ValueError("OOS was already opened in this output directory")
            if not lockfile.exists():
                dump(lockfile, lock)
            sealed_lock = load(lockfile)
            if sealed_lock != lock:
                raise ValueError("Existing IS lock differs from this run")
            check_inference_lock(sealed_lock["protocol"], inference)
            if is_only:
                if audit["market_http_requests"] or before != protected_paths():
                    raise RuntimeError("IS network or protected-file check failed")
                return
            with marker.open("x", encoding="utf-8") as stream:
                stream.write(digest(lockfile) + "\n")
        result = evaluate(db, paths, days, sealed_lock, industries)
    if audit["market_http_requests"] or before != protected_paths():
        raise RuntimeError("Offline or protected-file check failed")
    result.update(market_http_requests=0, calm_protocol_sha256=digest(CALM_LOCK), e4m_v3=lock["e4m_v3"], macro_v3=lock["macro_v3"],
                  is_lock_sha256=digest(lockfile), pit800_st_source="5pct_band_proxy")
    (out/"phase25a_report.md").write_text(report(result), encoding="utf-8", newline="\n")
    dump(receipt, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--lake", type=Path, default=ROOT.with_name("ashare-leader-rotation-phase20")/"data/lake")
    parser.add_argument("--is-only", action="store_true")
    parser.add_argument("--n-perm", type=int, default=PHASE25A_DRAWS,
                        help="Number of paired permutations per contrast, sealed before OOS")
    args = parser.parse_args()
    args.out = args.out.resolve()
    if "reports" in {part.casefold() for part in args.out.parts} and not args.out.is_relative_to(OUT):
        parser.error("Use the Phase 25A output directory or a path outside historical reports")
    with forbid_http() as audit:
        run(args.out, args.lake, args.is_only, audit, n_perm=args.n_perm)
    print(json.dumps(dict(status="ok", **audit)), flush=True)


if __name__ == "__main__":
    main()
