# Phase 21 多市场研究湖

本阶段沿用 [Phase 20 湖仓](lake_schema_phase20.md) 的根目录。默认 `data/lake/`，可用 `ASHARE_LAKE_DIR` 指向同一湖仓或隔离目录。扩展目录库为 `meta/catalog.duckdb`，注册原有中国股票视图、新增视图和 PIT 宏。目录库只存目录与元数据，不复制行情。Parquet 使用 ZSTD、100,000 行 row group 和原子文件替换。读取前应等写入进程结束。

`sync_watermarks` 按数据集记录最大已观测日期、更新时间、状态与行数。空回包与失败状态分别记录。单个分区原子提交，失败后可重跑相同范围。原始数据、缓存、凭据和数据库留在本地。

## 中国期货

默认同步 CU、AL、AU、AG、RB、LH、LC、IF。合约主档请求覆盖 SHFE、DCE、CZCE、INE、GFEX 和 CFFEX。真实日线按交易所和日期请求，避免逐合约请求。Tushare 不提供日线保证金率时，`margin_rate` 保持 NULL。请求间隔至少 2 秒，拒绝重定向。`--resume` 复用已落盘的脱敏交易所日批与仓单回包。

| 数据集 | 路径 | 行键和字段 |
|---|---|---|
| 合约主档 | `cn_futures/contracts.parquet` | 合约代码。品种、交易所、乘数、上市和退市日、报价单位 |
| 真实日线 | `cn_futures/daily_bars/exchange=XXX/year=YYYY/part.parquet` | 日期和合约。原始 OHLC、结算、前结算、成交量、持仓量、成交额 |
| 主力映射 | `cn_futures/dominant_map/part.parquet` | 日期和品种。主力、远月候选、切换标志、持仓观察日、滚动价比及价差 |
| 仓单聚合 | `cn_futures/warehouse_receipts/part.parquet` | 日期和品种。仓单总量、单位、仓库数、日变动、20 观察日去库率 |

主力只按交易所上一已观测会话的持仓量、成交量及到期日决定，只向更远月推进。品种在已观测会话缺行情时，下一会话没有可用持仓证据。首次同步需要一个前置交易日作为观察基底。换月价比为旧合约前一日结算除以新合约前一日结算，价差为新结算减旧结算。连续价格累乘滚动价比，既有历史不会因后续滚动重写。`v_cn_futures_dominant_bars` 同时给出连续信号价和真实合约行情，撮合应使用原始开盘价、结算价并单独扣移仓成本。`v_cn_futures_inventory_signals` 联查 20/60 日动量与仓单 5/20 观察日去库率。仓单沿用 Phase 19 去重、统计行排除和单位校验，跨日也不混用单位。

## 美国股票与 ETF

| 数据集 | 路径 | 行键和字段 |
|---|---|---|
| 原始分钟线 | `us_equity/raw_bars_1m/year=YYYY/month=MM/YYYY-MM-DD.parquet` | 按 symbol、UTC 时间、source 排序。含美东交易日、TINYINT 盘段、原始 OHLCV/VWAP、UINTEGER 成交笔数 |
| 原始日线 | `us_equity/raw_bars_1d/year=YYYY/bars_1d.parquet` | symbol、trading_date、source。由未复权 SIP 分钟线的 RTH 生成 |
| 拆合股 | `us_equity/corp_actions/splits.parquet` | 带来源前缀的 event_id、symbol、ex_date、split_from、split_to、adj_type、source |
| 现金分红 | `us_equity/corp_actions/dividends.parquet` | 带来源前缀的 event_id、symbol、ex_date、实际每股派息额、div_type、USD、source |
| 基底因子 | `us_equity/derived/daily_pit_factors.parquet` | symbol、交易日或除权日、p_split、p_total |

盘段使用美东 04:00–09:30、09:30–16:00、16:00–20:00 和其余时段，分别编码 0、1、2、3。标准半日市按 13:00 截断 RTH 日线。异常临时休市需额外日历证据。选择 `1d` 只保留日线，远端仍需可用的 SIP 分钟历史，以得到精确 RTH 参考价。选择 `1m` 同时生成日线因子基底。同步读取前 10 个自然日作为参考价预热。

Alpaca 固定 `feed=sip` 和 `adjustment=raw`，通过 `/v1/corporate-actions` 获取分红和拆合股。Massive REST 固定 `adjusted=false`，从新版 Stocks 公司行为接口取得实际派息，只采用服务商域名的游标。Massive 可通过 `--flat-files` 走 S3 SIP gzip 日文件，由 DuckDB 转换纳秒时间并计算美东盘段。原文件没有 VWAP 时保留 NULL。Alpaca 使用 ALPACA_API_KEY 和 ALPACA_API_SECRET。Massive 读取 MASSIVE_API_KEY，S3 另需 MASSIVE_S3_KEY 与 MASSIVE_S3_SECRET。环境变量优先于本地 `.env`。

原始行情按来源保留。研究视图对同一证券日期优先选择 Alpaca 日线，分钟使用同源数据。公司行动按同证券、除权日和类别优先 Alpaca，保留同源多笔事件。默认七天的公司行动回溯按 event_id 更新。`dim_security` 预留 FIGI 与有效区间，当前登记首次观测的稳定代码。代码变更与退市覆盖须单独验收。

拆股日因子为 `split_from / split_to`。拆股和现金分红同日发生时，先用拆股因子换算上一 RTH 收盘，再算 `max(0.000001, 1 - 现金派息 / 换算后前收)`。用 `EXP(SUM(LN(r)))` 计算累积基底，以受影响日前一行作为增量重算种子。初始行情之前的事件不改变已观测区间的归一化基底。

`pit_bars_1m(symbol, start_date, as_of_date)` 和 `pit_bars_1d(symbol, start_date, as_of_date)` 只进行一次当日因子关联和一次共享锚查询。前复权价格乘 `p_total(T)/p_total(d)`，前复权量乘 `p_split(d)/p_split(T)`，信号全收益价为 `raw_close/p_total(d)`。质检标记无拆股的 45% 以上全收益断层。内存补齐仅在首笔成交后前向填充收盘并将缺失分钟的量置零。撮合要求原始成交记录。

## 10,000 USDT ETF 回测

默认池为 QQQ、SPY、SMH、XLE、XLV、EEM、GLD、TLT。月频或固定锚双周调仓，21/63/126 日收益按 25%/40%/35% 合成，只持正动量标的。Top 3、排名缓冲 4、63 日波动率倒数加权，候选不足时按空缺槽保留 USDT。IS 和 OOS 的切分由 CLI 指定，固定参数在读取行情前落锁。对照零成本同策略、SPY 买入持有与八 ETF 月度等权。OOS Calmar 做 200 次配对块置换，每块 20 个交易日。

分钟模式使用 15:45 开始的分钟线收盘作为信号，15:50 原始开盘卖出，下一会话 09:35 原始开盘买入，15:59 开始的分钟线收盘盯市。半日市不在提前收盘后生成信号。只有日线时标记 `daily_proxy`，T 日收盘估算信号与卖出，次日开盘买入。存在部分分钟线却缺少必要价格时中止，也可显式执行一轮日线代理。

固定每单 `max(0.35, 名义额 × 0.001)`、单向 5 bp 滑点和 5 USDT 最小订单额。常规调整阈值 350 USDT，退出清仓仍须满足 5 USDT 下限。卖款锁定至 T+1，除息日按实际持股确认税后应收，第五个交易日结算。默认预扣税 30%，允许配置。现金账本采用 Decimal。零费对照沿用下单时点与阈值。研究按 1 USD 对 1 USDT 估值。

## 显式入口

~~~powershell
$PY = 'D:/projects/ashare-leader-rotation/data/fetch_cache/runtimes/batch1-py311/Scripts/python.exe'
& $PY -B -X utf8 scripts/sync_cn_futures_lake.py --products CU,AL,AU,AG,RB,LH,LC,IF --start-date 2024-01-02 --end-date 2024-01-12 --resume
& $PY -B -X utf8 scripts/sync_us_equity_lake.py --provider alpaca --start-date 2023-01-03 --end-date 2024-12-31 --timeframe 1d --corp-backfill-days 7
& $PY -B -X utf8 scripts/run_phase21_us_etf_study.py --start-date 2023-07-03 --is-end 2023-12-29 --end-date 2024-12-31
~~~

同步入口是唯一可触发行情服务的入口。回测和测试使用 `forbid_http()`。研究默认把锁文件、中文报告、裁决、净值、账本与置换结果写到 `reports/phase21_multimarket_lake/`。缺少有效 ETF 输入时退出。合成验收结果只用于测试，状态单中记载本次真实数据覆盖。
