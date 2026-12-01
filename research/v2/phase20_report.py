"""Chinese report rendered from Phase 20 audit rows."""
from research.v2.phase20_extremes_resonance import BOTTOM, TOP


def fmt(value, precision=2):
    return "—" if value is None else f"{value:.{precision}f}"


def render(lock, verdict, events, stats, draws, cases, benchmark, build):
    pick=lock["selection"]
    p_values={(r["pool"],r["capital"],r["baseline"]):r["p_upper"] for r in draws}
    lines=[
        "# Phase 20 多市场研究湖与双侧顶底实证",
        "",
        f"**裁决 {verdict['verdict']}。** PIT800 结果为敏感性研究。签发包缺少逐日 ST 名单，完整 PIT800 验收待补。",
        "",
        "## 数据边界与会话",
        "",
        "沪深 300 与中证 800 按签发月度成员生效日回放。原包缺少月内调整、原始公告时点和历史行业生效记录。行业采用签发时的分类，历史板块宽度可能受行业变更影响。PIT300_ex688 沿用 E4M 的科创排除。PIT800 剔除科创、停牌及签发涨跌停价呈对称 ±5% 的交易日。该筛查可漏掉特殊涨跌停制度下的 ST 日。",
        "",
        "| 窗口 | 首个会话 | 末个会话 | 会话数 |",
        "|---|---|---|---:|",
    ]
    for name,row in next(iter(benchmark.values()))["calendar"].items():
        lines.append(f"| {name} | {row['first']} | {row['last']} | {row['sessions']} |")
    lines += ["",f"签发数据审计记录 `stock_issues={build['stock_issues']}`，`etf_issues={build['etf_issues']}`。"
              "研究回放未运行生产回放。ETF 数据可用于当日收盘后。",
              "", "| ETF | 开市行数 | 首日 | 末日 | 官方复权因子行数 |", "|---|---:|---|---|---:|"]
    for code,row in build["etf_coverage"].items():
        lines.append(f"| {code} | {row['rows']} | {row['first']} | {row['last']} | {row['official_factor_rows']} |")
    lines += ["","## 研究湖验收","",
              "两个股票池各抽查 20 日 × 50 股，OHLCV、复权因子、开市和成员状态的最大误差均为 0。"
              "同一运行环境测量读取至聚合结果的耗时。DuckDB 与 NPZ 都计算 Bias20、Wilder RSI14、VolRatio20、Ret60 和行业宽度。",
              "", "| 池 | DuckDB 秒 | NPZ 秒 | 最大聚合误差 |","|---|---:|---:|---:|"]
    for pool,row in benchmark.items():
        lines.append(f"| {pool} | {fmt(row['duckdb']['elapsed_seconds'])} | {fmt(row['npz']['elapsed_seconds'])} "
                     f"| {row['max_abs_aggregate_difference']:.3g} |")
    lines += ["","湖内期货和美股仅有契约与回归夹具。生产 SQLite 本轮未挂载。",
              "", "## 事件审计", "",
              "以当日为复权锚计算价格指标。价格与量均线用已开市观察，板块回看用交易所日历会话。"
              "B3 要求当日仍满足 B1 且过去五个会话出现个股超跌和行业 B2。T1b 用独立的 1.8 倍量能门槛加弱收。"
              "ValueDiv 对正 PE 股票等权合成盈利收益率和非负股息率的截面中位秩。"
              "每个层级的完整样本量、阻断、尾部分位数和板块选股对照见 [底侧 CSV](phase20_bottom_events.csv) 和 [顶侧 CSV](phase20_top_events.csv)。",
              "",
              "从下一开盘到目标日收盘的收益采用复权因子比。开盘触及任一涨跌停或停牌的样本计入阻断。到期收盘缺失单独计数。"
              "同池超额使用信号日池内、同一持有期且可计算的等权样本。IS 和 OOS 的事件信号及到期日都须落在各自窗口。"
              "显著性使用共同事件日的等权差值及 20 会话块符号随机化，单尾阈值 0.05。少于五个有效块记为证据不足。",
              "", "| 池 | 信号 | 20D IS 样本 | IS 超额 % | 20D OOS 样本 | OOS 超额 % | OOS 均值 % |",
              "|---|---|---:|---:|---:|---:|---:|"]
    grouped={(r["pool"],r["signal"],r["window"]):r for r in events["bottom"]+events["top"] if r["horizon"]==20}
    for pool in benchmark:
        for name in (*BOTTOM,*TOP):
            a,b=(grouped[pool,name,window] for window in ("IS","OOS"))
            lines.append(f"| {pool} | {name} | {a['labels']} | {fmt(a['excess_pct'])} | {b['labels']} "
                         f"| {fmt(b['excess_pct'])} | {fmt(b['mean_pct'])} |")
    lines += ["","### 顶侧卖飞风险","",
              "| 池 | 20D OOS 信号 | 下跌率 % | P90 % | 续涨超 15% |","|---|---|---:|---:|---:|"]
    for pool in benchmark:
        for name in (TOP[0],TOP[1],TOP[4],TOP[5]):
            r=grouped[pool,name,"OOS"]
            lines.append(f"| {pool} | {name} | {fmt(r['win_pct'])} | {fmt(r['p90_pct'])} | {fmt(r['up_15_pct'])}% |")
    lines += ["","## 卫星仓与混编","",
              f"IS 锁定 **{pick['signal']} / {pick['selector']} / {pick['hold_days']}D**。"
              "以 45 万元 L3 Calmar、Sharpe 和策略键对各池排序，两池秩和最低的组合胜出。同秩优先 PIT300。",
              "",
              "五个等权槽、行业最多两槽。开盘按组合权益的 20% 限制每槽，超额超过一手时安排减仓。挂买最长五个会话。"
              "T2 减半，无法按一手减半时退出。T3 进入 MA10 保护状态。硬止损按含权价格从买入成交价下跌 10% 触发。"
              "涨跌停、停牌、ADV 与权益锁定会延迟卖单。卫星仓使用每股 1 分滑点与冻结记账层的费税、整手、FIFO 和公司行动逻辑。",
              "",
              "三柱基准沿用 Phase 15 观察盘的 60% E4M 与 40% 三资产 Sharpe 逆波动组合。E4M 和三柱原始资金规模复跑均按签发期末净值对账。"
              "80/20 混编按各腿实际初始资金模拟，年度权重重置每边收费 10 bp。四个窗口均从同一 W1 净值截取。",
              "组合检验固定基准日收益，将实际混编相对基准的日收益乘数按整块重排，使用加一校正计算单尾 p_upper。",
              "",
              "| 池 | 资金 | OOS 账本 | CAGR % | MaxDD % | Calmar | Calmar Δ | 熊市 MaxDD Δ pp | p_upper |",
              "|---|---:|---|---:|---:|---:|---:|---:|---:|"]
    lookup={(r["pool"],r["capital"],r["book"],r["window"]):r for r in stats}
    for r in stats:
        if r["window"]!="OOS":
            continue
        pool,cap,book=r["pool"],r["capital"],r["book"]
        bear=lookup[pool,cap,book,"W_Bear"].get("max_dd_change_pp")
        p=p_values.get((pool,cap,book.split("_80_")[0])) if "_80_" in book else None
        lines.append(f"| {pool} | {cap:,} | {book} | {fmt(r['cagr_pct'])} | {fmt(r['max_dd_pct'])} "
                     f"| {fmt(r['calmar'])} | {fmt(r.get('calmar_lift'))} | {fmt(bear)} | {fmt(p,3)} |")
    lines += ["","[全部组合窗口与摩擦指标](phase20_satellite_l3_summary.csv) · [置换结果](phase20_blend_placebo_mc.csv) · [硬门槛与事件统计](phase20_verdict.json)",
              "", "## 北方稀土与所属行业", "",
              "复盘选择各状态最早出现且有有效 20D 标签的会话。行业沿用签发分类，强度和共振比例均按相应历史池计算。",
              "",
              "| 池 | 日期 | 行业 | 状态 | 行业样本 | Bias20 % | RSI14 | 量比 | 超跌占比 % | 过热占比 % | 20D 收益 % | 20D 超额 % |",
              "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    names=dict(b2=BOTTOM[2],b3=BOTTOM[3],t1=TOP[1],t2=TOP[4],t3=TOP[5])
    for r in cases:
        def pct(key):
            return fmt(r[key]*100) if r[key] is not None else "—"
        lines.append(f"| {r['pool']} | {r['date']} | {r['industry']} | {names[r['flag']]} | {r['sector_n'] or '—'} "
                     f"| {pct('bias20')} | {fmt(r['rsi14'])} | {fmt(r['volratio20'])} | {pct('bottom_share')} "
                     f"| {pct('top_share')} | {pct('raw_return')} | {pct('excess')} |")
    if not cases:
        lines.append("| — | — | — | 签发池无有效个案 | — | — | — | — | — | — | — | — |")
    lines += ["","生产契约、历史签发产物和两份冻结引擎的前后指纹在 [审计清单](phase20_manifest.json)。本轮入湖与研究阶段行情网络尝试均为 0。",""]
    return "\n".join(lines)
