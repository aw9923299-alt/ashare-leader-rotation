"""Offline Phase 21 10,000 USDT ETF study on locally synced SIP data."""
import argparse
import csv
from datetime import date
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from research.lake.catalog import connect
from research.lake.offline import dump, forbid_http
from research.lake.schemas import lake_root
from research.lake.us_pit_factors import audit_us_lake_quality
from research.us_equity.binance_stocks_backtest import ETF_POOL, INITIAL, IDEAL, Frictions, dec
from research.us_equity.binance_stocks_backtest import load_tape, paired_placebo, replay, statistics

REPO = Path(__file__).resolve().parents[1]


def write_csv(path,header,rows):
    with path.open("w",encoding="utf-8",newline="") as stream:
        writer = csv.writer(stream,lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def study(conn,output,start,is_end,end,execution,frequency,tax, *, on_progress=None):
    import numpy as np

    if not start<is_end<end or not 0<=tax<=1:
        raise ValueError("An ordered IS/OOS split and a valid dividend tax rate are required")
    # The research parameters are fixed and durably recorded before reading the price/return tape.
    output.mkdir(parents=True,exist_ok=True)
    dump(output/"phase21_is_lock.json",dict(start=str(start),is_end=str(is_end),end=str(end),etfs=ETF_POOL,
                                             execution=execution,frequency=frequency,dividend_tax=float(tax),
                                             initial_usdt=float(INITIAL),top_k=3,buffer_rank=4,
                                             lookbacks=(21,63,126),momentum_weights=(.25,.40,.35),vol_days=63))
    stage = "加载 DuckDB 行情切片"
    if on_progress:
        on_progress(stage, 0, 1, "校验并读取研究区间行情")
    findings = audit_us_lake_quality(conn)
    if any(r["symbol"] in ETF_POOL and r["trading_date"]<=end for r in findings):
        raise ValueError("US quality audit flagged a study ETF")
    tape = load_tape(conn,start,end,execution=execution)
    if on_progress:
        on_progress(stage, 1, 1, "行情切片已读取")
    rules = Frictions(dividend_tax=tax)
    runs = {
        "binance_dual_momentum": (rules,"momentum",frequency),
        "zero_cost_dual_momentum": (IDEAL,"momentum",frequency),
        "spy_buy_hold": (rules,"spy_hold","monthly"),
        "eight_etf_equal_weight": (rules,"equal_weight","monthly"),
    }
    equity = {}
    accounts = {}
    stage = "回放 4 组策略与通道摩擦"
    if on_progress:
        on_progress(stage, 0, len(runs), "开始策略回放")
    for completed, (key, (friction, strategy, clock)) in enumerate(runs.items(), 1):
        equity[key],accounts[key] = replay(tape,start,end,rules=friction,strategy=strategy,frequency=clock)
        if on_progress:
            on_progress(stage, completed, len(runs), "策略回放完成", {"current_item": key})
    days = [d for d,_ in equity["binance_dual_momentum"]]
    masks = {"IS":np.array([d<=is_end for d in days]),"OOS":np.array([d>is_end for d in days])}
    if any(mask.sum()<2 for mask in masks.values()):
        raise ValueError("IS and OOS must each have at least two trading sessions")
    daily = {}
    rows = []
    for model,curve in equity.items():
        value = np.array([v for _,v in curve])
        series = value/np.r_[float(INITIAL),value[:-1]]-1
        for window,mask in masks.items():
            dates = [day for day,keep in zip(days,mask,strict=True) if keep]
            daily[model,window] = dates,series[mask]
            metrics = statistics(dates,series[mask])
            rows.append(dict(model=model,window=window,first=str(dates[0]),last=str(dates[-1]),
                             execution_granularity=tape.execution_granularity,**metrics))
    distributions = {}
    dates,binance = daily["binance_dual_momentum","OOS"]
    stage = "执行 200 次块配对置换检验"
    comparators = ("spy_buy_hold", "eight_etf_equal_weight", "zero_cost_dual_momentum")
    if on_progress:
        on_progress(stage, 0, len(comparators), "开始样本外对照")
    for completed, comparator in enumerate(comparators, 1):
        distributions[comparator] = paired_placebo(dates,binance,daily[comparator,"OOS"][1])
        if on_progress:
            on_progress(stage, completed, len(comparators), "完成一组对照的 200 次置换", {"current_item": comparator})
    stage = "写出报告与裁决"
    if on_progress:
        on_progress(stage, 0, 1, "生成裁决与净值报告")
    test = distributions["spy_buy_hold"]
    binance_metrics = next(r for r in rows if r["model"]=="binance_dual_momentum" and r["window"]=="OOS")
    lift,p = test["observed_calmar_lift"],test["p_upper"]
    status = ("OOS_OUTPERFORMED_SPY" if lift is not None and lift>0 and p is not None and p<=.10
              and binance_metrics["cagr"]>0 else "OOS_BELOW_SPY" if lift is not None and lift<=0 else "OOS_INCONCLUSIVE")
    verdict = dict(status=status,execution_granularity=tape.execution_granularity,market_http_requests=0,
                   oos_comparisons={m:{k:v for k,v in r.items() if k!="null_lifts"} for m,r in distributions.items()},
                   results=rows, initial_usdt=float(INITIAL), observations=len(days))
    dump(output/"phase21_verdict.json",verdict)
    header = list(rows[0])
    write_csv(output/"phase21_results.csv",header,[tuple(r[k] for k in header) for r in rows])
    write_csv(output/"phase21_equity.csv",["date",*runs],
              [(d,*(equity[m][i][1] for m in runs)) for i,d in enumerate(days)])
    write_csv(output/"phase21_placebo.csv",["baseline","draw","null_calmar_lift"],
              [(m,i,v) for m,r in distributions.items() for i,v in enumerate(r["null_lifts"],1)])
    write_csv(output/"phase21_fills_and_dividends.csv",["model","date","symbol","event","shares","price","gross_usdt","fee_or_tax_usdt"],
              [(m,tape.days[i],s,kind,n,price,gross,fee) for m,acct in accounts.items()
               for i,s,kind,n,price,gross,fee in acct.ledger])
    lines = ["# Phase 21 美股 ETF 研究", "", f"裁决 **{status}**。执行粒度为 `{tape.execution_granularity}`。",
             "", "| 模型 | 窗口 | 实际起止 | 会话 | CAGR | 最大回撤 | Calmar |",
             "|---|---|---|---:|---:|---:|---:|"]
    for r in rows:
        calmar = f"{r['calmar']:.3f}" if r["calmar"] is not None else "—"
        lines.append(f"| {r['model']} | {r['window']} | {r['first']} 至 {r['last']} | {r['sessions']} "
                     f"| {r['cagr']:.2%} | {r['max_drawdown']:.2%} | {calmar} |")
    if tape.execution_granularity=="daily_proxy":
        lines.extend(["", "日线代理用当日收盘同时决定信号并估算卖出，买入用下一市场会话开盘。"])
    lines.extend(["", "每个 OOS 对照使用 200 次、每块 20 个交易日的成对标签置换。",
                  "", "[裁决和样本外比较](phase21_verdict.json) · [每日权益](phase21_equity.csv)"])
    (output/"phase21_report.md").write_text("\n".join(lines)+"\n",encoding="utf-8",newline="\n")
    if on_progress:
        on_progress(stage, 1, 1, "报告与裁决已写出")
    return verdict


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date",required=True,type=date.fromisoformat)
    parser.add_argument("--is-end",required=True,type=date.fromisoformat)
    parser.add_argument("--end-date",required=True,type=date.fromisoformat)
    parser.add_argument("--execution",choices=("auto","minute","daily_proxy"),default="auto")
    parser.add_argument("--frequency",choices=("monthly","biweekly"),default="monthly")
    parser.add_argument("--dividend-tax",type=dec,default=dec(".30"))
    parser.add_argument("--output",type=Path,default=REPO/"reports/phase21_multimarket_lake")
    args = parser.parse_args()
    with forbid_http() as network:
        catalog = lake_root(REPO)/"meta/catalog.duckdb"
        if not catalog.is_file():
            parser.error("Local Phase 21 catalog required. Sync ETF SIP and corporate actions explicitly first.")
        with connect(catalog,read_only=True) as conn:
            result = study(conn,args.output,args.start_date,args.is_end,args.end_date,
                           args.execution,args.frequency,args.dividend_tax)
        if network["attempts"]:
            raise RuntimeError("Offline study attempted network access")
    print(result["status"],result["execution_granularity"])
    return 0


if __name__=="__main__":
    raise SystemExit(main())
