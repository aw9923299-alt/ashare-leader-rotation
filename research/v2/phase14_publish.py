"""Publish hash-bound Phase 14 conclusions and the archive API payload."""

import csv

from research.v2.audit import digest
from research.v2.phase13_artifacts import read, write, write_bytes
from research.v2.phase14_artifacts import COMPILED, DATA_MANIFEST, MANIFEST, OUT, capture
from research.v2.phase14_books import BASE, SOFT
from research.v2.phase14_study import LEGACY, PRIMARY
from research.v2.phase14_walkforward import WF_DEFENSE, WF_FULL, WF_MACRO

PILLAR = "phase14_pillar_summary.csv"
SOFT_SUMMARY = "phase14_soft_defense_summary.csv"
FOLDS = "phase14_walkforward_folds.csv"
PLACEBO = "phase14_placebo_mc.csv"
VERDICT = "phase14_verdict.json"
API = "phase14_archive.json"
REPORT = "phase14_report.md"


def load_csv(name):
    with (OUT / name).open(encoding="utf-8", newline="") as path:
        return list(csv.DictReader(path))


def num(row, field):
    value = row.get(field)
    return float(value) if value not in (None, "") else None


def pick_rows(rows):
    return {(r["key"], r["window"]): r for r in rows if r["level"] == "3"
            and r["capital"] == str(PRIMARY) and r["clock"] == "ANN"}


def show(value, digits=2):
    return "—" if value is None else f"{value:.{digits}f}"


def results(pillar, soft, folds, draws, lock):
    lookup = pick_rows(pillar + soft)
    wf = {r["key"]: r for r in folds if r["fold"] == "STITCHED"}
    trials = {(r["key"], r["window"], r["metric"], r["baseline"]): r for r in draws if r["kind"] == "distribution"}

    def delta(a, b, field):
        return num(a, field) - num(b, field)

    def tested(key, window, metrics):
        return all((key, window, metric, BASE) in trials and num(trials[key, window, metric, BASE], "p_lower") > .05
                   for metric in metrics)

    w1, base = (lookup[k, "W1"] for k in ("STATIC_THREE_PILLAR", BASE))
    oos, base_oos = (lookup[k, "OOS"] for k in ("STATIC_THREE_PILLAR", BASE))
    indicators = dict(
        wf_drawdown_delta_pp=delta(wf[WF_FULL], wf[BASE], "max_dd_pct"), w1_drawdown_delta_pp=delta(w1, base, "max_dd_pct"),
        w1_max_dd_pct=num(w1, "max_dd_pct"), wf_calmar_delta=delta(wf[WF_FULL], wf[BASE], "calmar"),
        oos_calmar_delta=delta(oos, base_oos, "calmar"), win_folds=int(wf[WF_FULL]["beats_e4m"]),
        w1_turnover_change_pct=num(w1, "turnover_delta_vs_e4m_pct"))
    gates = dict(wf_and_w1_drawdown=indicators["wf_drawdown_delta_pp"] >= 5 and
                 indicators["w1_drawdown_delta_pp"] >= 5 and indicators["w1_max_dd_pct"] > -20,
                 wf_and_oos_calmar=indicators["wf_calmar_delta"] >= .15 and indicators["oos_calmar_delta"] >= .15,
                 win_folds=indicators["win_folds"] >= 4, turnover=indicators["w1_turnover_change_pct"] <= 15,
                 paired=tested(WF_FULL, "WF_OOS", ("calmar", "max_dd_improvement_pp")) and
                 tested("STATIC_THREE_PILLAR", "OOS", ("calmar", "max_dd_improvement_pp")))
    verdict = {WF_FULL: dict(status="PASS_NEXT_GEN_OBSERVER" if all(gates.values()) else "ARCHIVE_ONLY",
                             statically_locked="STATIC_THREE_PILLAR", indicators=indicators, gates=gates)}
    for key in SOFT:
        row, out = lookup[key, "W1"], lookup[key, "OOS"]
        indicators = dict(industry_reduction_pp=num(base, "top_industry_max_pct") - num(row, "top_industry_max_pct"),
                          turnover_change_pct=num(row, "turnover_delta_vs_e4m_pct"),
                          cagr_delta_pp=num(row, "cagr_delta_vs_e4m_pp"), oos_calmar_delta=delta(out, base_oos, "calmar"),
                          wf_calmar_delta=delta(wf[WF_DEFENSE], wf[BASE], "calmar") if key == lock["defense"] else None)
        gates = dict(locked_in_is=key == lock["defense"], industry_reduction=indicators["industry_reduction_pp"] >= 15,
                     turnover=indicators["turnover_change_pct"] <= 15, cagr=indicators["cagr_delta_pp"] >= -.50,
                     oos_and_wf_calmar=indicators["oos_calmar_delta"] >= 0 and indicators["wf_calmar_delta"] is not None
                     and indicators["wf_calmar_delta"] >= 0,
                     stock_hit_rate=tested(key, "OOS", ("stock_hit_rate_20d_pct",)) and
                     tested(WF_DEFENSE, "WF_OOS", ("stock_hit_rate_20d_pct",)))
        verdict[key] = dict(status="PASS_DEFENSE_UPGRADE" if all(gates.values()) else "ARCHIVE_ONLY",
                            indicators=indicators, gates=gates)
    for key, window in lookup:
        if window == "W1" and key not in (BASE, LEGACY):
            verdict.setdefault(key, dict(status="ARCHIVE_ONLY"))
    for key in (WF_MACRO, WF_DEFENSE):
        verdict[key] = dict(status="ARCHIVE_ONLY")
    return dict(rows=verdict, promoted=[key for key, v in verdict.items() if v["status"].startswith("PASS")],
                paired_draws=200, capital=PRIMARY, level=3)


def api_payload(pillar, soft, folds, data, decision, lock):
    p, s = pick_rows(pillar), pick_rows(soft)
    windows = ("W1", "OOS", "STRESS_2018", "STRESS_2026")
    mixes = tuple(f"{lock['defense']}__{lock['macro']}__{w}_{100-w}" for w in (70, 60, 50))

    def lean(row):
        fields = ("cagr_pct", "max_dd_pct", "calmar", "ann_oneway_turnover_pct_true", "top_industry_max_pct",
                  "turnover_delta_vs_e4m_pct", "stock_hit_rate_20d_pct")
        return {field: num(row, field) for field in fields}

    return dict(nasdaq_status=data["nasdaq_status"], factor_difference_bp=num(data.get("split_audit") or {}, "factor_difference_bp"),
                macro=lock["macro"], defense=lock["defense"], promoted=decision["promoted"],
                comparisons=[dict(key=key, window=window, **lean(p[key, window]))
                             for key in (BASE, LEGACY, *mixes) for window in windows],
                soft=[dict(key=key, status=decision["rows"].get(key, {}).get("status"),
                           **lean(s[key, "W1"])) for key in (BASE, *SOFT)],
                folds=[dict(fold=int(r["fold"]), key=r["key"], train_end=r["train_end"], first=r["first"],
                            last=r["last"], won_e4m=r["beats_e4m"] == "True", won_phase10=r["beats_phase10"] == "True",
                            macro=r["macro"], defense=r["defense"], **lean(r)) for r in folds
                       if r["fold"] != "STITCHED" and r["key"] in (WF_MACRO, WF_DEFENSE, WF_FULL)])


def render(data, status, locked, payload, folds, decision, evidence, pillars):
    lines = ["# Phase 14 纯跨资产三柱、软分散与 6 折滚动验证", "", "## 纳指公告核销", "",
             f"公告请求累计 {data['announcement_http_requests_total']} 次，最近一次重跑新增 "
             f"{data['announcement_http_requests']} 次，Tushare HTTP {data['tushare_http_requests']} 次。"
             f" 纳指状态为 {data['nasdaq_status']}。"]
    if row := data.get("split_audit"):
        lines += ["", f"沪市 2015-01-05 至 2026-11-20 共 {data['sessions']} 个会话。纳指有 "
                  f"{data['raw_daily_rows']} 条开市日线，2022-01-13 全日停牌。2022-01-14 开盘前过夜持仓按 5 倍折算，"
                  f"供应商因子 {row['provider_factor_ratio']} 较官方比例偏高 {show(num(row, 'factor_difference_bp'), 4)} bp。"
                  f"复牌供应商前收 {row['provider_pre_close']} 元，按前一收盘价除以 5 得 {row['official_mark_reference']} 元。"
                  " 信号用官方折算因子和 ETF 自身开市序列。",
                  "", "[上海证券交易所公告](https://www.sse.com.cn/disclosure/fund/announcement/c/new/2022-01-04/513100_20220104_1_0U96WMU8.pdf)"
                  " · [国泰基金拆分结果](https://static.cninfo.com.cn/finalpage/2022-01-14/1212179309.PDF)",
                  "", "2021-07-26 供应商前收与前一收盘价存在独立差异，复权比例当日保持 1，差异已逐日登记。"]
    elif data["reason"]:
        lines += ["", data["reason"]]
    lines += ["", "## 纯跨资产压舱柱", "",
              f"先通过 {status['archive_anchor_rows']} 组 E4M、DEF50 和 Phase 10 60/40 锚点。"
              f" 静态 IS 锁定 {locked['defense']} 与 {locked['macro']}。"
              " 2018 与 2026 回撤窗截取 W1 已有持仓，窗口初值取前一交易日净值。",
              "", "组合各腿按分配资金分别回放，年度净值划转每边 10 bp。"
              " 划转沿用分腿收益路径。整手与 ADV 拦截以各腿初始资金核算。组合 ETF 胜率对应压舱腿。",
              "", "| 方案 | 窗口 | CAGR % | MaxDD % | Calmar | 纳指 / 黄金 / 国债拦截 |",
              "| --- | --- | ---: | ---: | ---: | --- |"]
    by_pillar = pick_rows(pillars)
    for row in payload["comparisons"]:
        p = by_pillar[row["key"], row["window"]]
        hits = " / ".join(p["cap_hits_" + c] for c in ("513100.SH", "518880.SH", "511010.SH"))
        lines.append(f"| {row['key']} | {row['window']} | {show(row['cagr_pct'])} | {show(row['max_dd_pct'])} | "
                     f"{show(row['calmar'], 3)} | {hits} |")
    mixes = {locked["macro"], *(f"{locked['defense']}__{locked['macro']}__{mix}_{100-mix}" for mix in (70, 60, 50))}
    lines += ["", "| W1 方案 | 资金元 | 513100 拦截 | 518880 拦截 | 511010 拦截 |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for row in pillars:
        if row["window"] == "W1" and row["clock"] == "ANN" and row["level"] == "3" and row["key"] in mixes:
            hits = [row["cap_hits_" + c] for c in ("513100.SH", "518880.SH", "511010.SH")]
            lines.append(f"| {row['key']} | {row['capital']} | " + " | ".join(hits) + " |")
    lines += ["", "## 防御软分散", "",
              "| 方案 | W1 CAGR % | W1 MaxDD % | 年换手 % | 换手增幅 % | 单行业峰值 % |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in payload["soft"]:
        lines.append(f"| {row['key']} | " + " | ".join(show(row[k]) for k in (
            "cagr_pct", "max_dd_pct", "ann_oneway_turnover_pct_true", "turnover_delta_vs_e4m_pct", "top_industry_max_pct")) + " |")
    lines += ["", f"2026-11-26 截面状态为 {status['forward']['status']}。个股持仓来自已入账行情，"
              "缺少已核销前瞻报价的红利 ETF 行单列目标权重和缺证状态。",
              "", "## 扩展样本外验证", "",
              "每折只以训练截止日可见净值排名。测试使用从 2016 年起预热的锁定候选，"
              "精确截取连续测试日收益。切换当天对变动的资金份额收取每边 10 bp，末折覆盖 2025 至 2026 年冻结日。",
              "三条赛道及两条基线的连续日净值以分计。 [滚动样本外净值](phase14_walkforward_equity.csv)",
              "", "| 折 | 训练末日 | 测试窗 | 锁定防御 | 锁定压舱 | 三柱 MaxDD % | 三柱 Calmar | 胜 E4M | 胜原 60/40 |",
              "| --- | --- | --- | --- | --- | ---: | ---: | --- | --- |"]
    for row in payload["folds"]:
        if row["key"] == WF_FULL:
            lines.append(f"| {row['fold']} | {row['train_end']} | {row['first']}—{row['last']} | {row['defense']} | {row['macro']} | "
                         f"{show(row['max_dd_pct'])} | {show(row['calmar'], 3)} | {'是' if row['won_e4m'] else '否'} | "
                         f"{'是' if row['won_phase10'] else '否'} |")
    lines += ["", "| 7 年拼接 | CAGR % | MaxDD % | Sharpe | Calmar | 胜 E4M / 6 |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in folds:
        if row["fold"] == "STITCHED":
            values = " | ".join(show(num(row, key), 3) for key in ("cagr_pct", "max_dd_pct", "sharpe", "calmar"))
            lines.append(f"| {row['key']} | {values} | {row['beats_e4m']} |")
    lines += ["", "## 配对置换与裁决", "",
              f"所有锁定项对 E4M 和原 60/40 分别进行每窗 200 次配对置换，块长 20 个交易日。"
              f" CSV 共包含 {status['placebo_draw_rows']} 条指标置换记录，含 Calmar、回撤收窄和适用项的选股胜率检验。",
              "", "| 赛道 | 裁决 | 未满足门槛 |", "| --- | --- | --- |"]
    for key in (WF_FULL, *SOFT):
        row = decision["rows"][key]
        gates = "、".join(k for k, ok in row["gates"].items() if not ok) or "—"
        lines.append(f"| {key} | {row['status']} | {gates} |")
    lines += ["", "## 工程验收", "",
              f"起止哈希覆盖 {evidence['protected_count']} 个受保护路径及 {len(evidence['phase9b_compiled_before'])} 个 Phase 9B 编译文件。"
              f" Stage 2 HTTP {status['stage2_http_requests']}。stock_issues = {status['coverage']['stock_issues']}，"
              f"etf_issues = {status['coverage']['etf_issues']}，production_replay = {status['coverage']['production_replay']}。",
              "", "| ETF | 行数 | 首日 | 末日 | 可用时点 |", "| --- | ---: | --- | --- | --- |"]
    lines += [f"| {k} | {v['rows']} | {v['first']} | {v['last']} | {v['availability']} |"
              for k, v in status["coverage"]["etf_coverage"].items()]
    lines += ["", *(f"- {k} SHA-256 {v}" for k, v in evidence["frozen_engine_sha256"].items())]
    if evidence.get("validation"):
        lines += ["", "| 验证 | 退出码 | 结果 |", "| --- | ---: | --- |"]
        lines += [f"| {key} | {r['exit_code']} | {r['result']} |" for key, r in evidence["validation"].items()]
    return "\n".join(lines) + "\n"


def publish():
    evidence = capture()
    data = read(COMPILED / DATA_MANIFEST)
    status, lock = (read(OUT / name) for name in ("phase14_study_status.json", "phase14_is_selection_lock.json"))
    pillar, soft, folds, draws = (load_csv(name) for name in (PILLAR, SOFT_SUMMARY, FOLDS, PLACEBO))
    decision = results(pillar, soft, folds, draws, lock)
    payload = api_payload(pillar, soft, folds, data, decision, lock)
    write(OUT / VERDICT, decision)
    write(OUT / API, payload)
    write_bytes(OUT / REPORT, render(data, status, lock, payload, folds, decision, evidence, pillar).encode("utf-8"))
    evidence.update(stage1=data, study=status, stage2_http_requests=status["stage2_http_requests"],
                    data_manifest_sha256=digest(COMPILED / DATA_MANIFEST),
                    report_sha256={p.name: digest(p) for p in OUT.iterdir() if p.is_file()
                                   and p.suffix in (".csv", ".json", ".md") and p != MANIFEST})
    write(MANIFEST, evidence)
