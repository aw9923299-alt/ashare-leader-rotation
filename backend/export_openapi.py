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

DOCUMENT = """# Phase 18A.2 持仓过热锁利提示 API

`GET /api/v1/workbench/positions/{symbol}/analysis` 的 `PositionAnalysisDetail`
新增可空、可缺省的 `overheat_lock_hint`。客户端可从该字段读取状态、数据日期、
20 日乖离率、14 日 RSI、10 日收益率和 MA10 参考价。

乖离率分母为最近 20 个有效交易日的前复权收盘均价。RSI 使用 Wilder 14 日平滑。
10 日收益使用相隔 10 个有效交易日的收盘价，MA10 为最近 10 个有效交易日的前复权收盘均价。
历史截至持仓签发行情日期，并受已签发市场日期约束。

乖离率达到 8% 且 Wilder RSI 达到 70 为过热，单项达到为升温，两项均低于阈值为正常。
震荡市可依既定纪律分批锁利。强趋势中将 MA10 用作右侧保护参考，在收盘有效跌破后复核。
签发行情不足时提示数据不足。期货返回空值。提示为只读信息。

既有端点沿用 [Phase 18A 契约](api_contract_phase18a.md)。
运行 `python -m backend.export_openapi` 生成本版契约，追加 `--check` 核对字节一致性。

[OpenAPI 3.1](../backend/openapi_phase18a2.json)
"""


def serialize(spec):
    return json.dumps(spec, ensure_ascii=False, indent=2) + "\n"


def contents():
    spec = app.openapi()
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 18A.2 requires OpenAPI 3.1")
    legacy = deepcopy(spec)
    schemas = legacy["components"]["schemas"]
    schemas.pop("OverheatLockHint")
    schemas["PositionAnalysisDetail"]["properties"].pop("overheat_lock_hint")
    if PHASE18A.read_bytes() != serialize(legacy).encode("utf-8"):
        raise RuntimeError("Phase 18A contract differs beyond the additive overheat hint")
    return {
        PHASE18A2: serialize(spec),
        ROOT / "docs/api_contract_phase18a2.md": DOCUMENT,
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
