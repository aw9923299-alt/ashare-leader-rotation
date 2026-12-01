# Phase 20 本地研究湖契约

Python 使用项目指定的 3.11 研究环境，依赖锁在 `requirements-lake.txt`。根目录默认为 `data/lake/`，可通过 `ASHARE_LAKE_DIR` 隔离。两个入口启用 `forbid_http()`，DuckDB 关闭扩展自动安装和自动加载。

```powershell
$PY = 'D:/projects/ashare-leader-rotation/data/fetch_cache/runtimes/batch1-py311/Scripts/python.exe'
& $PY -B -X utf8 scripts/build_phase20_lake.py
& $PY -B -X utf8 scripts/run_phase20_extremes_study.py
```

入湖入口接受 `--pit300-dir` 与 `--pit18b-dir`，路径指向相应 `compiled/`。自动探测顺序为当前工作树、主工作树、Phase 18B 工作树。18B manifest SHA-256 必须匹配 Phase 19 签发值，编译文件逐一核对清单。18B 的证券主档来自同一签发包相邻的 `raw/catalog/`，文件指纹在 `reused_sources_sha256` 中。建库会在生成的湖目录中更新 Parquet 和视图。移动已构建的湖后，应重建 DuckDB 视图以更新绝对路径。

## 中国股票与 ETF

| 数据集 | 目录 | 行键及列类型 |
|---|---|---|
| PIT800 日线 | `cn_equity/daily_bars/year=YYYY/part.parquet` | `trade_date DATE, ts_code VARCHAR`。`open, high, low, close, pre_close, vol, amount, adj_factor, up_limit, down_limit, pe_ttm, pb, dv_ttm, turnover_rate, circ_mv DOUBLE`，`is_open BOOLEAN` |
| PIT300 原包日线 | `cn_equity/daily_bars_pit300/year=YYYY/part.parquet` | 同上。保留各自签发的价格、权益事件对齐和停牌数据 |
| 证券主档 | `cn_equity/instruments.parquet` | `ts_code, name, industry VARCHAR`，`list_date, delist_date DATE`，`is_star BOOLEAN` |
| PIT 成员 | `cn_equity/index_members/pool=PIT{300,500,800}/members.parquet` | `trade_date DATE`，`ts_code, pool VARCHAR`，`in_pool BOOLEAN` |
| ETF 日线 | `cn_equity/etf_daily_bars/part.parquet` | `trade_date DATE, ts_code VARCHAR, is_open BOOLEAN`。`open, high, low, close, pre_close, vol, amount, adj_factor, official_adj_factor DOUBLE` |
| 公司行动 | `cn_equity/corp_actions.parquet` | `ts_code, asset, action_type VARCHAR`，`ann_date, ex_date, pay_date DATE`，`div_cash, ratio DOUBLE` |

日线以源日历密集存储。未开市或未上市的源缺失值映射为 SQL NULL。成员磁盘文件以日为粒度，仅存 `in_pool=true`，查询用 `LEFT JOIN` 并将缺席解释为 false。成员日粒度仍沿用签发的月度生效规则。原包的 `turnover_rate_f` 保存为 `turnover_rate`，数值沿用原单位。股票与 ETF 的 `vol` 单位为手，`amount` 为千元。

跨资产 ETF 为 510880.SH、511010.SH、513100.SH、518880.SH。ETF5 签发包用于基准账本，九只 ETF 的统一湖视图保留 Phase 14 的研究复权因子与官方复权因子。股票送转的 `ratio` 表示每股新增份额，ETF 拆分的 `ratio` 表示拆分后与拆分前的份额比。未披露的日期或数值保留 NULL。特殊股东转移保留披露日和转移比例，实际执行复用签发包的权利登记与到账逻辑。股票回测按原包分别加载公司行动，避免用 PIT800 的权益版本覆盖 PIT300 账本。

行业字段来自签发时分类。PIT800 缺少逐日历史 ST 名单，研究输出将对称 ±5% 涨跌停带筛查列为代理口径。签发源也缺少月内成分调整和公告原始时点。上述限制随裁决输出。

## 中国期货

| 数据集 | 目录 | 列 |
|---|---|---|
| 合约日线 | `cn_futures/daily_bars/exchange=XXX/year=YYYY/part.parquet` | `trade_date DATE`，`contract_code, underlying, exchange VARCHAR`，`open, high, low, close, settle, pre_settle, vol, oi, amount, multiplier, margin_rate DOUBLE` |
| 主力换月映射 | `cn_futures/dominant_map/part.parquet` | `trade_date DATE`，`underlying, dominant_contract, next_contract VARCHAR`，`roll_ratio, roll_spread DOUBLE` |
| 仓单 | `cn_futures/warehouse_receipts/part.parquet` | `trade_date DATE`，`underlying, exchange, unit, warehouses VARCHAR`，`total_vol DOUBLE` |

`v_cn_futures_dominant_execution` 按当日、标的和真实合约代码联查撮合价格，保留下一合约、换月比率与价差。缺少真实日线时对应的撮合价为 NULL。当前验收用合成换月夹具，无正式期货行情。

## 美国股票

| 数据集 | 目录 | 列 |
|---|---|---|
| 原始日线 | `us_equity/daily_bars/year=YYYY/part.parquet` | `ts_utc TIMESTAMP, trade_date_ny DATE, symbol VARCHAR`，`open, high, low, close, volume, vwap DOUBLE` |
| 原始分钟线 | `us_equity/min_bars/symbol=XXX/year=YYYY/part.parquet` | 与日线相同，日历日按纽约时区赋值 |
| 公司行动 | `us_equity/corp_actions/part.parquet` | `symbol VARCHAR, ex_date DATE, action_type VARCHAR, split_from DOUBLE, split_to DOUBLE, cash_amount DOUBLE` |

数据提供方应交付原始未复权价格。UTC 时间以无时区 `TIMESTAMP` 存储，写入校验纽约交易日和分区年。查询示例如下。

```sql
SET VARIABLE as_of_date = DATE '2023-01-20';
SELECT * FROM v_us_equity_pit_bars WHERE symbol = 'XYZ';
SELECT * FROM us_equity_pit_daily(DATE '2023-01-20');
SELECT * FROM us_equity_pit_min(DATE '2023-01-20');
```

观察日决定可用事件集合。历史行只应用 `trade_date_ny < ex_date AND ex_date <= as_of_date` 的事件。拆分价格因子是 `split_from/split_to`，拆分量因子取倒数。现金分红因子采用 `1 - cash_amount/前一个交易日收盘价`，同日拆分先将参考收盘价换成拆分后每股单位。分红缺少有效参考收盘会阻断复权查询。视图保留原始列并添加复权后的价格、量和因子。没有设置观察日时视图返回空结果。当前验收用合成日线与分钟线夹具。

## SQLite 只读桥接

`attach_production_sqlite_ro(conn, shadow_dir)` 可挂载三个 SQLite 库。查找同目录的库，以及 `wallet/` 和 `observer_v15/` 下的对应库。仅从本机加载与 DuckDB 版本兼容的 `sqlite` 扩展，挂载语句均显式指定 `TYPE SQLITE, READ_ONLY`。缺文件或扩展时直接失败。运行环境没有扩展缓存时，夹具校验拒绝挂载、只读命令和 SQLite 原生只读拒写，真实 DuckDB 挂载需要本地扩展后复验。

## 研究隔离

持久 DuckDB 只含外部 Parquet 视图、SQL 宏与清单校验表。研究中间表为临时表。IS 候选读取限制在签发截断日，并将选定参数和代码、输入指纹先写入锁文件，再执行 W1 和 OOS 评估。两套池分别产生事件和组合结果，采用同一个 IS 参数锁。W1 各子窗使用连续持仓轨迹。
