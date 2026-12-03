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
PHASE24_PREFIX = "/api/v1/data-center/phase24/"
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


def serialize(spec):
    return json.dumps(spec, ensure_ascii=False, indent=2) + "\n"


def phase24_contract(spec):
    paths = {k: v for k, v in spec["paths"].items() if k.startswith(PHASE24_PREFIX)}
    source = spec["components"]["schemas"]
    selected = set()

    def visit(value):
        if isinstance(value, dict):
            ref = value.get("$ref", "")
            if ref.startswith("#/components/schemas/"):
                name = ref.rsplit("/", 1)[-1]
                if name not in selected:
                    selected.add(name)
                    visit(source[name])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(paths)
    return dict(openapi=spec["openapi"], info={"title": "Phase 24 Data Center", "version": "24.0"}, paths=paths,
                components={"schemas": {name: value for name, value in source.items() if name in selected}})


def contents():
    for name, expected in HISTORICAL_CONTRACTS.items():
        if sha256((ROOT / "backend" / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Signed OpenAPI bytes changed: {name}")
    live = app.openapi()
    spec = deepcopy(live)
    spec["paths"] = {k: v for k, v in spec["paths"].items() if not k.startswith(PHASE24_PREFIX)}
    spec["components"]["schemas"] = {k: v for k, v in spec["components"]["schemas"].items()
                                     if not k.startswith("Phase24")}
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 23 requires OpenAPI 3.1")
    legacy = deepcopy(spec)
    legacy["paths"] = {k: v for k, v in legacy["paths"].items() if not k.startswith("/api/v1/data-center/")}
    schemas = legacy["components"]["schemas"]
    for name in list(schemas):
        if name.startswith("DataCenter"):
            del schemas[name]
    if (ROOT / "backend/openapi_phase22.json").read_bytes() != serialize(legacy).encode("utf-8"):
        raise RuntimeError("Phase 22 differs beyond the additive Data Center contract")
    return {PHASE23: serialize(spec), ROOT / "docs/api_contract_phase23.md": DOCUMENT,
            PHASE24: serialize(phase24_contract(live))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check",action="store_true")
    args = parser.parse_args()
    for path, data in contents().items():
        if path.is_file() and path.read_bytes() == data.encode("utf-8"):
            continue
        if args.check or path != PHASE24:
            parser.exit(1, f"Stale API contract: {path.relative_to(ROOT)}\n")
        path.write_text(data, encoding="utf-8", newline="\n")


if __name__=="__main__":
    main()
