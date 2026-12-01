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

PHASE22 = ROOT / "backend/openapi_phase22.json"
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
}
SCAN_PATH = "/api/v1/workbench/extremes-scan"
SCAN_MODELS = ("PoolExtremesScanResponse", "SectorBreadthItem", "ExtremesScanItem",
               "ExtremesScanSummary", "ExtremesBottomBuckets", "ExtremesTopBuckets")
RADAR_ADDITIONS = ("top_regime", "top_regime_label", "action_stance", "vol_ratio_20d", "ret_60d_pct",
                   "sector_name", "sector_size", "sector_overheat_pct", "sector_oversold_pct", "bottom_tier")

DOCUMENT = """# Phase 22 双侧极值与板块共振 API

持仓诊断和模型推荐沿用 [Phase 19 API](api_contract_phase19.md) 的极值区间和指标。
`overheat_lock_hint` 保持原契约，期货的 `extremes_radar` 为空。
股票的 `extremes_radar` 增加可空、可省略的分型、立场、20 日量比、60 日涨幅、
行业规模和顶底宽度、底侧分层。量比及滚动均线使用有效开市观测，包含观察日。
价格按观察日动态前复权，收益和全部宽度字段在接口中以百分数返回。

过热分流顺序为 T1a、T1b、T1、T3、T2。T3 提示使用 MA10 右侧移动保护。
B3 要求当日个股仍满足 B1、前五个市场会话曾出现个股 B0 与行业 B2，且行业当日等权上涨
至少 1.5%、上涨家数至少 70%。B4 在 B2 或 B3 中筛选全池正盈利标的 ValueDiv 前 30%，
人数向上取整。历史编译截面使用签发当日估值，前瞻收盘包使用该包已经披露的估值观测，
通常为前一交易日。缺失估值保留空值。

`GET /api/v1/workbench/extremes-scan`（`getWorkbenchExtremesScan`）在最新签发交易日扫描
`PIT300_ex688` 全部成员。`scanned_count` 为成员数，停牌股计入成员数，其停牌日不产生信号。
行业宽度使用至少 3 只有效股票的行业，仅显示当日顶侧或底侧触发比例达到 30% 的行业。
`reversal_triggered` 表示板块满足 B3 的历史聚集和当日宽度条件，个股仍须单独满足 B3。

底侧分为黄金双击、共振观察和高危隔离。黄金双击按行业内超跌深度秩与 ValueDiv 秩的
和排序。高危隔离包括亏损、估值过高、估值缺失或缺乏共振的深度超跌股。
顶侧分别展示 T1a/T1b/T1/T2 锁利观察与 T3 趋势保护。未分型过热仍保留个股原提示。
Phase 20 11 年 PIT 审计中，PIT300_ex688 的 B4 样本外 20 日上涨胜率为 67.4%（625 个事件）。

行情计算复用内存签发视图，钱包与 E4M 标记使用本地只读快照。
`market_http_requests` 恒为 0。运行 `python -m backend.export_openapi --check` 可核对本版字节一致性
及全部历史 OpenAPI SHA-256。

[OpenAPI 3.1](../backend/openapi_phase22.json)
"""


def serialize(spec):
    return json.dumps(spec, ensure_ascii=False, indent=2) + "\n"


def contents():
    for name, expected in HISTORICAL_CONTRACTS.items():
        if sha256((ROOT / "backend" / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Signed OpenAPI bytes changed: {name}")
    spec = app.openapi()
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 22 requires OpenAPI 3.1")
    legacy = deepcopy(spec)
    legacy["paths"].pop(SCAN_PATH)
    schemas = legacy["components"]["schemas"]
    for name in SCAN_MODELS:
        schemas.pop(name)
    radar = schemas["ExtremesRadarHint"]
    for field in RADAR_ADDITIONS:
        prop = radar["properties"].pop(field)
        if field in radar.get("required", ()) or {"type": "null"} not in prop.get("anyOf", ()):
            raise RuntimeError(f"Phase 22 field must be optional and nullable: {field}")
    if (ROOT / "backend/openapi_phase19.json").read_bytes() != serialize(legacy).encode("utf-8"):
        raise RuntimeError("Phase 19 differs beyond the additive Phase 22 route and fields")
    return {
        PHASE22: serialize(spec),
        ROOT / "docs/api_contract_phase22.md": DOCUMENT,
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
