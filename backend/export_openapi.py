"""Export the additive live contract and preserve signed earlier contracts."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT
from backend.app.main import app

PHASE23 = ROOT / "backend/openapi_phase23.json"
PHASE24 = ROOT / "backend/openapi_phase24.json"
PHASE25 = ROOT / "backend/openapi_phase25.json"
PHASE26 = ROOT / "backend/openapi_phase26.json"
PHASE26_DOC = ROOT / "docs/api_contract_phase26.md"
SIGNED_PHASES = {
    PHASE24: "fd0583207928a9ead1359ca85c1d84317a04d998b066c55b3b9ddfbd6e4ff2ad",
    PHASE25: "3a6ec6f7b09a4e1953b1ecad6251a496066c03a409ce165361c98734d54aa1bb",
}
HISTORICAL_CONTRACTS = {
    "openapi.json": "f891e8073656ce3a1073fe07e4f2abadcfb2eef2bf7e1ae698eb01b8d16ba06b",
    "openapi_phase11.json": "3c264f7cd0023b4271abdc4a6ec8e952d57d0275850e681e0b8065927c7948c4",
    "openapi_phase12.json": "d94d97fb6f0b32b2b351fac9a63b729634414e9c10b8f9346602218f148bd112",
    "openapi_phase15.json": "b559b4801a686319e8cb6d2ef3292eb56042219681469ae77a6f8171d07961c6",
    "openapi_phase16.json": "673f95fd51496c9feb1d92acf092c5799ca0913ba81b0abf69bfee52802d690f",
    "openapi_phase17.json": "a23901731f4685fb7c4427a115e7e9ef8df9a922a359aacc5bae4e083090696d",
    "openapi_phase18a.json": "2780076defa224824065e1674e3dbaeeb2dd399869573e971b78e27a08c11e6e",
    "openapi_phase18a2.json": "d4a1c48a0dabc06f06637b7c6ab3ae0d7930ab1975d5acaa7b75583cded7d50e",
    "openapi_phase19.json": "c47106cf6672b48b0a9ae8ec461254d995e88d120f03e75ae5fba3cc710d2c47",
    "openapi_phase22.json": "def7483f8ec88c8ab4ea6592782aab3ce97df4d67ed13cd7314e177805201ae8",
    "openapi_phase23.json": "1b289342451ac21857d5e5ebc17ef3affc890b85c0d8a3bd920518ef37abd102",
}
SCAN_PATH = "/api/v1/workbench/extremes-scan"
RADAR_ADDITIONS = ("top_regime", "top_regime_label", "action_stance", "vol_ratio_20d", "ret_60d_pct",
                   "sector_name", "sector_size", "sector_overheat_pct", "sector_oversold_pct", "bottom_tier")

DOCUMENT = """# Phase 23 数据中心 API

数据中心提供独立的任务记录和脱敏日志。继承驾驶舱的认证与写权限，
原有运维任务继续使用 [Phase 22 及历史契约](api_contract_phase22.md)。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | /api/v1/data-center/overview | 环境就绪状态、A 股简报、研究湖水位和结果 |
| POST | /api/v1/data-center/runs | 提交白名单任务 |
| GET | /api/v1/data-center/runs | 最近任务，limit 为 1 至 100 |
| GET | /api/v1/data-center/runs/{run_id} | 查询单次运行及阶段进度 |
| GET | /api/v1/data-center/runs/{run_id}/logs | 日志尾部，max_bytes 为 256 至 262144 |
| POST | /api/v1/data-center/runs/{run_id}/cancel | 请求中止排队或执行中的工作进程 |

写请求要求同源、可写运行环境与 \`X-Shadow-Ops: 1\`。提交成功返回 HTTP 202。
A 股追平、美股入湖和期货入湖要求显式传入 \`allow_market_http: true\`。
纯离线重跑要求该值为 false。不同任务仅接收本身定义的参数，错误参数返回 HTTP 422。
A 股任务与既有运维任务使用同一执行锁，研究湖任务使用独立的研究湖锁。
同域冲突返回 HTTP 409。

任务状态包括排队、执行、成功、失败、中断和取消。工作进程按阶段原子保存进度，
通过应用生成的固定事件记录进度日志，同时过滤子进程的非结构化输出。
中止后可用原参数重启任务复用已提交的日包和分区回执。GET 请求只读取市场数据，
可以回收失去工作进程的运行记录，\`market_http_requests\` 恒为 0。
该字段描述读取接口的网络行为。用户确认的在线任务由独立进程访问数据源。

美股报告保存在研究湖内，历史报告保持原样。美股权益曲线最多返回 241 点，保留首尾。
期货收益率与仓单去库率以百分数表示。研究湖依赖或数据缺失时保留可用的 A 股简报。

[OpenAPI 3.1](../backend/openapi_phase23.json)
"""

PHASE26_DOCUMENT = """# Phase 26 模拟持仓 API

模拟仓独立写入 `{PHASE7A_DIR}/paper/paper_portfolios.sqlite3`。历史信号、开收盘行情与官方净值来自本地已入账数据，`market_http_requests` 恒为 0。写请求要求可写环境、同源校验及 `X-Shadow-Ops: 1`。

| 方法 | 路径（相对 `/api/v1/paper`） | 用途 |
| --- | --- | --- |
| GET | /models | 模型可用性、信号日期、目标、签发参考锚点 |
| GET / POST | /portfolios | 筛选或新建模拟仓 |
| POST | /portfolios/bootstrap-default | 幂等创建缺失的活跃默认对比仓，逐模型返回结果 |
| PATCH / DELETE | /portfolios/{portfolio_id} | 编辑、归档或恢复、物理删除 |
| POST | /portfolios/{portfolio_id}/rebalance-preview | 按已入账开盘生成差额订单和费用 |
| POST | /portfolios/{portfolio_id}/rebalance | 核对预览并原子执行，可传覆写价 |
| POST | /sync | 补算收盘净值并按期开盘自动执行 |
| GET | /portfolios/{portfolio_id}/analytics | 绩效、FIFO、暴露和官方模型偏差 |
| GET | /portfolios/{portfolio_id}/fills | 分页查询或全量 CSV 下载 |
| GET | /compare | 按公共交易日或各自起跑资金归一化并对比 |

`GET /models` 返回 `items` 和按比较顺序排列的 `default_comparison_models`。模型项的 `in_default_comparison` 表示成员资格，仓位的 `is_default_suite` 标记由一键初始化创建的仓位。旧版模拟库的仓位读取时标记为 false，首次写入时补齐字段。

一键初始化默认每仓 450,000 元、标准 L3、启用自动调仓并回溯。回溯未传 `start_day` 时，取当前可用默认模型最早信号日中的最晚日期作为共同起点，并按各模型的本地覆盖验证。前瞻模式取最新入账交易日。已存在的活跃默认仓保留原设置。若某模型资料不足，返回 `skipped_unavailable` 和原因，其余模型继续处理。

后端按整数分记账。股票报价单位为分，ETF 报价单位为厘。权重取自各模型的本地信号与签发袖子配置。前瞻仓默认全现金，历史仓仅在信号后的已入账开盘日执行。市场休市、停牌和限价按本地证据判断。人工执行可以选择已入账成交日并覆写价，价格必须符合最小报价单位及当日价格限制。预览令牌可校验期间变动，成交后重复请求返回冲突。

CAGR 使用自然日，日频风险比率与单边换手使用每年 242 个交易日。样本不足 20 个交易日时保留可计算值并标注样本短。FIFO 以买卖配对片段计数，盈亏纳入双边费用，滑点已经体现在成交金额。官方偏差按双方重叠区间计算。分解依次比较标准开盘整手、同信号同开盘的碎股估计、实际执行及官方曲线，公式余项单列为模型口径残差。没有足够重叠日时缺失的指标返回 null。

[OpenAPI 3.1](../backend/openapi_phase26.json)
"""


def serialize(spec):
    return json.dumps(spec, ensure_ascii=False, indent=2) + "\n"


def contents():
    for name, expected in HISTORICAL_CONTRACTS.items():
        if sha256((ROOT / "backend" / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Signed OpenAPI bytes changed: {name}")
    spec = app.openapi()
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 23 requires OpenAPI 3.1")
    previous = deepcopy(spec)
    schemas = previous["components"]["schemas"]
    for name in ("AttackTargetComparison", "V3PillarAnchor", "V3PillarLine", "V3ReferenceTicket"):
        del schemas[name]
    pillar = schemas["ThreePillar"]
    del pillar["properties"]["v3_key"]
    pillar["required"].remove("v3_key")
    for field, name in (("lines", "V3PillarLine"), ("reference_tickets", "V3ReferenceTicket")):
        items = pillar["properties"][field]["items"]["anyOf"]
        items.remove({"$ref": "#/components/schemas/" + name})
        pillar["properties"][field]["items"], = items
    schemas["PillarPoint"]["properties"]["route"]["enum"].remove("THREE_PILLAR_V3")
    if PHASE23.read_bytes() != serialize(previous).encode("utf-8"):
        raise RuntimeError("Phase 23 differs beyond the additive V3 observer contract")

    legacy = deepcopy(previous)
    legacy["paths"] = {k: v for k, v in legacy["paths"].items() if not k.startswith("/api/v1/data-center/")}
    schemas = legacy["components"]["schemas"]
    for name in list(schemas):
        if name.startswith("DataCenter"):
            del schemas[name]
    if (ROOT / "backend/openapi_phase22.json").read_bytes() != serialize(legacy).encode("utf-8"):
        raise RuntimeError("Phase 22 differs beyond the additive Data Center contract")
    return {PHASE23: serialize(previous), PHASE25: serialize(spec),
            ROOT / "docs/api_contract_phase23.md": DOCUMENT}


def phase24_contents():
    return {PHASE24: serialize(app.state.phase24_openapi())}


def phase26_contents():
    return {PHASE26: serialize(app.state.phase26_openapi()), PHASE26_DOC: PHASE26_DOCUMENT}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check",action="store_true")
    args = parser.parse_args()
    for path, expected in SIGNED_PHASES.items():
        if sha256(path.read_bytes()).hexdigest() != expected:
            parser.exit(1, f"Signed OpenAPI bytes changed: {path.relative_to(ROOT)}\n")
    for path, data in (contents() | phase24_contents() | phase26_contents()).items():
        if path.is_file() and path.read_bytes() == data.encode("utf-8"):
            continue
        if args.check or path not in (PHASE26, PHASE26_DOC):
            parser.exit(1, f"Stale API contract: {path.relative_to(ROOT)}\n")
        path.write_text(data, encoding="utf-8", newline="\n")


if __name__=="__main__":
    main()
