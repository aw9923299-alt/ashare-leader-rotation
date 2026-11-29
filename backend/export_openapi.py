"""Export the additive live contract and preserve signed earlier contracts."""
import argparse
import json
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT
from backend.app.main import app

INTRO = """# Phase 18A 侧车同步与盘中执行护栏 API v1

服务默认监听本机 8000 端口，接口文档位于 `/docs`，实时规范位于 `/openapi.json`。
运行 `python -m backend.export_openapi` 生成本文件与 `backend/openapi_phase18a.json`。使用 `--check` 校验字节一致性。
Phase 1–17 接口见 [Phase 17 契约](api_contract_phase17.md)。

## 新增接口

| 方法 | 路径 | operationId | 用途 |
| --- | --- | --- | --- |
"""

DETAILS = """
## 数据口径

- 侧车同步返回最新入账日、最近核验日和同步状态。侧车异常独立于现役日更任务结果。
"""

def contents():
    spec = app.openapi()
    if not spec["openapi"].startswith("3.1."):
        raise RuntimeError("Phase 18A requires OpenAPI 3.1")
    table = []
    for path, methods in spec["paths"].items():
        if path not in {"/api/v1/ops/sidecar-status", "/api/v1/workbench/execution-guard"}:
            continue
        for method, metadata in methods.items():
            table.append(f"| `{method.upper()}` | `{path}` | `{metadata['operationId']}` | {metadata['summary']} |")
    return {
        ROOT/"backend/openapi_phase18a.json":json.dumps(spec,ensure_ascii=False,indent=2)+"\n",
        ROOT/"docs/api_contract_phase18a.md":INTRO+"\n".join(table)+"\n"+DETAILS,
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
