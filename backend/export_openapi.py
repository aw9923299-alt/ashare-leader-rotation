"""Export the additive live contract and preserve signed earlier contracts."""
import argparse
import json
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT
from backend.app.main import app

INTRO = """# Phase 17 个人多资产量化工作台 API v1

服务默认监听本机 8000 端口，接口文档位于 `/docs`，实时规范位于 `/openapi.json`。
运行 `python -m backend.export_openapi` 生成本文件与 `backend/openapi_phase17.json`。使用 `--check` 校验字节一致性。
Phase 1–16 接口见 [Phase 16 契约](api_contract_phase16.md)。

## 新增接口

| 方法 | 路径 | operationId | 用途 |
| --- | --- | --- | --- |
"""

DETAILS = """
## 账户与数据口径

- `all` 汇总股票、ETF 和国内期货。单资产域仅汇总该域。股票权益含现金，期货直接采用用户录入的账户权益。净敞口采用股票市值与期货有方向的名义价值，集中度使用绝对暴露。
- 股票采用已入账 PIT 截面估值。未知成本的浮盈亏为 `null`。估值、股息、IVOL、均线和流动性按可用维度重归一化。行业占比和组合 IVOL 试算忽略执行费用。
- 期货参考价为手工录入，保留原参考日期。换月倒计时采用自然日。未配置行情序列时，动量、期限结构、ATR 和持仓量维度为 `na`。
- 无个人快照时，推荐手数用 ¥450,000 参考资金并明确标记。存在个人快照但完整权益未知时，暂缓手数计算。
- 成交采用北京时间当日，记录实际成交数量和价格。股票买入按加权平均成本记账，卖出保留剩余成本。期货入账需要已有合约资料及参考价，按参考价计算保证金与成交差额。费用、公司行为及券商结算差异通过期后快照复核。

## 写操作

写操作要求 `X-Shadow-Ops: 1`、可信来源及可写模式。个人数据保存在 `PHASE7A_DIR/wallet/wallet_user.sqlite3`。
交易计划执行与钱包更新在同一事务中完成，重复执行返回 409。What-If 仅在内存试算，可在只读模式使用。
"""

def contents():
    spec = app.openapi()
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 17 requires OpenAPI 3.1")
    table = []
    for path, methods in spec["paths"].items():
        if not path.startswith("/api/v1/workbench/"):
            continue
        for method, metadata in methods.items():
            table.append(f"| `{method.upper()}` | `{path}` | `{metadata['operationId']}` | {metadata['summary']} |")
    return {
        ROOT/"backend/openapi_phase17.json":json.dumps(spec,ensure_ascii=False,indent=2)+"\n",
        ROOT/"docs/api_contract_phase17.md":INTRO+"\n".join(table)+"\n"+DETAILS,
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
