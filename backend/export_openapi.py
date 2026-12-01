"""Export the additive live contract and preserve signed earlier contracts."""
import argparse
from copy import deepcopy
import json
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT
from backend.app.main import app

PHASE18A = ROOT / "backend/openapi_phase18a.json"
PHASE18A2 = ROOT / "backend/openapi_phase18a2.json"
PHASE19 = ROOT / "backend/openapi_phase19.json"
ADDED_PATHS = ("/api/v1/workbench/hard-data", "/api/v1/workbench/observers/csi800-lvv")
ADDED_SCHEMAS = ("ExtremesRadarHint", "HardDataSnapshot", "HardDataCard", "HardDataPoint",
                 "Csi800ObserverSnapshot", "Csi800Holding", "Csi800NavPoint", "Csi800Rebalance")

DOCUMENT = """# Phase 19 工作台 API

`PositionAnalysisDetail` 和 `ModelRecommendation` 新增可空、可缺省的 `extremes_radar`。
判定基于签发历史的前复权收盘序列，有效交易日不足 20 天时返回 `unavailable`。
乖离达到 +8% 且 Wilder RSI14 达到 70 为过热。乖离不高于 −8% 且 RSI 不高于 32
为深度超跌。常规超跌阈值为 −6% 和 35。单项达到普通阈值为升温或偏冷。
期货返回空值，`overheat_lock_hint` 继续可用。

`GET /api/v1/workbench/hard-data` 读取铜、铝和生猪仓单、USD/CNH 及上金所现货金。
1D、5D、20D 按各序列的有效观测比较，缺失数据与有效零值分别表示。
独立库尚未同步时返回 `unconfigured`。

`GET /api/v1/workbench/observers/csi800-lvv` 读取零资金虚拟净值、持仓及月度调仓流水。
状态包括 `awaiting_first_snapshot`、`awaiting_evidence`、`ok` 和 `stale`。
观察器按月使用锁定规则 VD_LV_LT_VETO，实盘资金恒为 0。

新增接口均为本地只读，`market_http_requests` 恒为 0。既有端点继续沿用
[Phase 18A.2 契约](api_contract_phase18a2.md)。
运行 `python -m backend.export_openapi` 生成本版契约，用 `--check` 核对字节一致性。

[OpenAPI 3.1](../backend/openapi_phase19.json)
"""


def serialize(spec):
    return json.dumps(spec, ensure_ascii=False, indent=2) + "\n"


def contents():
    spec = app.openapi()
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 19 requires OpenAPI 3.1")
    legacy = deepcopy(spec)
    schemas = legacy["components"]["schemas"]
    for path in ADDED_PATHS:
        legacy["paths"].pop(path)
    for model in ("ModelRecommendation", "PositionAnalysisDetail"):
        if "extremes_radar" in schemas[model].get("required", ()):
            raise RuntimeError("Phase 19 radar must remain optional")
        schemas[model]["properties"].pop("extremes_radar")
    for model in ADDED_SCHEMAS:
        schemas.pop(model)
    if PHASE18A2.read_bytes() != serialize(legacy).encode("utf-8"):
        raise RuntimeError("Phase 18A.2 differs beyond the additive Phase 19 routes and fields")
    schemas.pop("OverheatLockHint")
    schemas["PositionAnalysisDetail"]["properties"].pop("overheat_lock_hint")
    if PHASE18A.read_bytes() != serialize(legacy).encode("utf-8"):
        raise RuntimeError("Phase 18A contract differs beyond the additive overheat hint")
    return {
        PHASE19: serialize(spec),
        ROOT / "docs/api_contract_phase19.md": DOCUMENT,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check",action="store_true")
    args = parser.parse_args()
    for path, data in contents().items():
        if args.check:
            if not path.is_file() or path.read_bytes() != data.encode("utf-8"):
                parser.exit(1,f"Stale API contract: {path.relative_to(ROOT)}\n")
        else:
            path.write_text(data,encoding="utf-8",newline="\n")


if __name__=="__main__":
    main()
