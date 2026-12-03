"""Manage the local cockpit and explicit Phase 21 research feeds."""

import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from zoneinfo import ZoneInfo

from backend.app.config import ROOT, Settings
from backend.app.services import csi800_observer_service, hard_data_service, observer_service, ops_service
from backend.app.services.phase19_offline import forbid_http
from backend.app.services.shadow_service import ticket_rows
from backend.app.services.workbench_service import extremes_scan
from core.integrity import require_runtime_guard
from deploy.local_docker import SIGNED_LEDGER, copy_runtime, no_link
from research.cn_futures.products import PRESETS
from scripts import poll_local_shadow as poll
from tushare_client import TushareClient


class WorkbenchError(RuntimeError):
    """An operator-facing message with no provider or credential details."""


def initialize_runtime(target=None):
    manifest = ROOT / SIGNED_LEDGER.parent / "phase7a_manifest.json"
    no_link(manifest)
    signed = json.loads(manifest.read_bytes())["artifact_sha256"][SIGNED_LEDGER.as_posix()]
    return copy_runtime(ROOT, signed, target=target)


def bind_runtime(target=None):
    runtime = initialize_runtime(target)
    os.environ.update(
        PHASE7A_DIR=str(runtime),
        PHASE7A_DB=str(runtime / SIGNED_LEDGER.name),
        PHASE7A_OPS_LOCK=str(runtime / "ops/execution.lock"),
        PHASE7A_MANIFEST=str(runtime / "phase7a_manifest.json"),
        PHASE7A_REPORTS=str(ROOT / "reports"),
        PHASE7A_ENGINE_LOCK=str(ROOT / "engine_integrity.json"),
        PHASE7A_FRONTEND_DIST=str(ROOT / "frontend/dist"),
        PHASE7A_SQLITE_WAL="0",
    )
    os.environ["PHASE11_LOCAL_RUNTIME"] = str(runtime) if target is not None else ""
    return Settings.from_env()


def frontend_stale(frontend):
    index = frontend / "dist/index.html"
    if not index.is_file():
        return True
    built = index.stat().st_mtime_ns
    inputs = (frontend / name for name in ("package.json", "package-lock.json", "index.html", "vite.config.ts"))
    return (any(p.is_file() and p.stat().st_mtime_ns > built for p in inputs)
            or any(p.is_file() and p.stat().st_mtime_ns > built for p in (frontend / "src").rglob("*")))


def build_frontend(frontend):
    node = ROOT / "data/fetch_cache/runtimes/node_modules/node/bin/node.exe"
    bundled_npm = frontend / ".npm-tools/cli/package/bin/npm-cli.js"
    env = os.environ.copy()
    if os.name == "nt" and node.is_file() and bundled_npm.is_file():
        npm = [str(node), str(bundled_npm)]
        env["PATH"] = str(node.parent) + os.pathsep + env.get("PATH", "")
    else:
        executable = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if not executable:
            raise WorkbenchError("找不到 npm，请安装项目要求的 Node.js。")
        npm = [executable]
    commands = ([] if (frontend / "node_modules").is_dir() else [["ci"]]) + [["run", "build"]]
    for args in commands:
        subprocess.run([*npm, *args], cwd=frontend, env=env, check=True)


def python_module(module, *args, env=None):
    return subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", module, *map(str, args)],
                          cwd=ROOT, env=env).returncode


def up(args):
    bind_runtime(args.runtime)
    frontend = ROOT / "frontend"
    if frontend_stale(frontend):
        if not args.no_build:
            build_frontend(frontend)
        else:
            print("前端产物缺失或过期，已按 --no-build 跳过构建。", file=sys.stderr)
    os.environ["PHASE11_AUTO_REFRESH"] = "0" if args.no_auto_refresh else "1"
    print(f"本地工作台 http://127.0.0.1:{args.port}/", flush=True)
    return python_module("uvicorn", "backend.app.main:app", "--host", "127.0.0.1",
                         "--port", args.port, "--no-proxy-headers")


def read_brief(settings, capital):
    with forbid_http() as audit:
        latest, _ = poll.latest(settings.database)
        order_rows = [r for r in ticket_rows(settings) if r["account"] == "E4M"]
        pillar = observer_service.three_pillar(settings, capital, latest)
        primary = next(r for r in pillar["reference_tickets"] if r["route"] == pillar["primary_key"])
        result = dict(
            ledger=dict(latest_session=latest, sidecar=ops_service.sidecar_status(settings).model_dump(mode="json")),
            reference=dict(three_pillar_capital_rmb=capital, e4m_reference_capital_rmb=450000,
                           e4m=order_rows, three_pillar=primary, macro_allocations=pillar["macro_allocations"]),
            extremes=extremes_scan(settings),
            hard_data=hard_data_service.snapshot(settings).model_dump(mode="json"),
            csi800=csi800_observer_service.snapshot(settings).model_dump(mode="json"),
        )
    return result | audit


def emit_brief(result, *, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, default=str, allow_nan=False, indent=2))
        return
    ledger, ref, radar, hard, observer = (result[k] for k in ("ledger", "reference", "extremes", "hard_data", "csi800"))
    sidecar = ledger["sidecar"]
    print(f"账本 {ledger['latest_session']}  三柱侧车 {sidecar['state']}  核销至 {sidecar['last_verified_day'] or '—'}")

    def order_lines(rows, description):
        return " / ".join(description(row) for row in rows) or "无参考指令"

    def e4m_line(row):
        if row["code"]:
            return f"{row['opening_day']} {row['side']} {row['code']} {row['shares']} 股"
        return f"{row['opening_day'] or '—'} {row['state']}"

    print("次日开盘参考")
    print(f"  E4M（¥{ref['e4m_reference_capital_rmb']:,}）", order_lines(ref["e4m"], e4m_line))
    primary = ref["three_pillar"]
    orders = order_lines(primary["items"], lambda row: f"{row['code']} {row['shares_delta']:+} 股")
    print(f"  三柱 60/40（¥{ref['three_pillar_capital_rmb']:,}） {primary['opening_day'] or '—'}"
          f"  {primary['status']}  {orders}")
    print("  压舱权重", " / ".join(f"{row['name']} {row['weight_pct']:.1f}%" for row in ref["macro_allocations"]))
    print(f"全池极值  {radar['as_of']}  {radar['pool']}  扫描 {radar['scanned_count']} 只")
    buckets = radar["bottom_buckets"] | radar["top_buckets"]
    for key, label in (("double_click", "B4 黄金双击"), ("resonance_watch", "B2/B3 共振观察"),
                       ("high_risk_isolated", "高危隔离"), ("trim_alerts", "T1/T2 锁利顶"),
                       ("trend_locks", "T3 缩量主升保护")):
        print(f"  {label}", " / ".join(f"{row['symbol']} {row['name']}" for row in buckets[key]) or "—")
    breadth = (f"{r['industry']} 超跌 {r['oversold_count']}/{r['sector_n']}，过热 {r['overheat_count']}/{r['sector_n']}"
               + ("，右侧反转" if r["reversal_triggered"] else "") for r in radar["sector_breadth"])
    print("  共振行业宽度", " / ".join(breadth) or "—")
    print(f"产业链与跨境硬数据  {hard['status']}")
    for item in hard["items"]:
        value = "—" if item["latest_value"] is None else f"{item['latest_value']:g} {item['unit']}"
        print(f"  {item['feed_key']}  {item['latest_date'] or '—'}  {value}  {item['trend_tag'] or '—'}")
    holdings = " / ".join(f"{row['symbol']} {row['shares']} 股" for row in observer["holdings"]) or "—"
    print(f"中证 800 零资金观察器  {observer['status']}  {observer['as_of'] or '—'}"
          f"  实盘资金 ¥{observer['real_capital_rmb']:g}  虚拟持仓 {holdings}")


def brief(args):
    with forbid_http():
        emit_brief(read_brief(bind_runtime(args.runtime), args.capital), as_json=args.json)
    return 0


def sync(args):
    settings = bind_runtime(args.runtime)
    if settings.api_read_only:
        raise WorkbenchError("当前是只读模式，无法更新本地账本。")
    result = poll.refresh_cycle(settings, datetime.now(poll.fs.CN),
                                max_sessions=args.max_sessions, skip_phase19=args.skip_phase19)
    print(json.dumps({k: v for k, v in result.items() if k != "analysis"}, ensure_ascii=False, default=str))
    emit_brief(read_brief(settings, 450000), as_json=False)
    return {"failed": 1, "already_running": 1, "pending_upstream_publication": 10}.get(result["state"], 0)


def latest_us_session(provider, stamp):
    # Only dates strictly before today's New York date may be used by delayed SIP feeds.
    end = stamp.astimezone(ZoneInfo("America/New_York")).date() - timedelta(days=1)
    start = end - timedelta(days=9)
    sessions = (bar["trading_date"] for chunk in provider.minutes(("SPY",), start, end)
                for bar in chunk if bar["symbol"] == "SPY" and bar["session"] == 1
                and start <= bar["trading_date"] <= end)
    day = max(sessions, default=None)
    if day is None:
        raise WorkbenchError("近十天无可核验的美股常规交易时段行情，请检查数据权限或指定 --end-date。")
    return day


def validate_probe(catalog, symbols, start, end, provider):
    from research.lake.catalog import connect

    with forbid_http(), connect(catalog, read_only=True) as conn:
        coverage = conn.execute(
            "SELECT DISTINCT symbol FROM v_us_raw_bars_1m "
            "WHERE trading_date BETWEEN ? AND ? AND session=1 AND source=?",
            [start, end, provider],
        ).fetchall()
    absent = sorted(set(symbols) - {row[0] for row in coverage})
    if absent:
        raise WorkbenchError(f"探路缺少常规交易时段的分钟线：{', '.join(absent)}。请检查数据权限。")


def research_lake():
    from research.lake.schemas import lake_root

    root = lake_root(ROOT)
    if any(p.name.casefold() == "reports" for p in (root, *root.parents)):
        raise WorkbenchError("湖仓不能位于历史报告目录。")
    for path in (root, root / "meta", root / "meta/catalog.duckdb", root / "meta/catalog.duckdb.wal"):
        no_link(path)
    return root


def lake_us(args):
    from research.lake.phase21_storage import local_credentials
    from research.lake.us_providers import Alpaca, Massive
    from scripts.sync_us_equity_lake import SYMBOLS

    names = ("ALPACA_API_KEY", "ALPACA_API_SECRET") if args.provider == "alpaca" else ("MASSIVE_API_KEY",)
    credentials = local_credentials(ROOT, names)
    absent = [key for key in names if not credentials[key].strip()]
    if absent:
        raise WorkbenchError(f"缺少 {', '.join(absent)}。请在环境变量或仓库 .env 中配置，然后重试。")
    end = args.end_date
    if end is None:
        provider = (Alpaca(*(credentials[k] for k in names)) if args.provider == "alpaca"
                    else Massive(credentials[names[0]]))
        end = latest_us_session(provider, datetime.now(ZoneInfo("America/New_York")))
    if args.start_date > end or (not args.skip_study and not args.start_date < args.is_end < end):
        raise WorkbenchError("日期范围或样本内外切分无效，可用 --skip-study 仅同步数据。")
    root = research_lake()
    base = ("--provider", args.provider, "--symbols", SYMBOLS, "--end-date", end, "--timeframe", "both")
    probe = max(args.start_date, end - timedelta(days=args.probe_days - 1))
    print(f"美股行情探路 {probe} 至 {end}", flush=True)
    with TemporaryDirectory(prefix="ashare-us-probe-") as temporary:
        env = os.environ | {"ASHARE_LAKE_DIR": temporary}
        code = python_module("scripts.sync_us_equity_lake", *base, "--start-date", probe, env=env)
        if code:
            return code
        validate_probe(Path(temporary) / "meta/catalog.duckdb", SYMBOLS.split(","), probe, end, args.provider)
    print(f"美股分钟线续采 {args.start_date} 至 {end}", flush=True)
    code = python_module("scripts.sync_us_equity_lake", *base, "--start-date", args.start_date, "--resume")
    if code or args.skip_study:
        return code
    output = Path(mkdtemp(prefix="phase21-us-study-", dir=root))
    code = python_module("scripts.run_phase21_us_etf_study", "--start-date", args.start_date, "--is-end",
                         args.is_end, "--end-date", end, "--frequency", args.frequency, "--execution", "minute",
                         "--output", output)
    if not code:
        print((output / "phase21_report.md").read_text(encoding="utf-8"))
        print(f"本次研究报告 {output / 'phase21_report.md'}")
    return code


def latest_futures_session(client, stamp):
    from research.pit.forward_session import CN

    local = stamp.astimezone(CN)
    cutoff = local.date() - timedelta(days=local.hour < 15)
    start = cutoff - timedelta(days=20)
    rows = client.query("trade_cal", dict(exchange="SSE", start_date=start.strftime("%Y%m%d"),
                                         end_date=cutoff.strftime("%Y%m%d")),
                        ("exchange", "cal_date", "is_open", "pretrade_date"))
    days = [date.fromisoformat(str(row["cal_date"])) for row in rows
            if row["exchange"] == "SSE" and str(row["is_open"]) == "1"]
    day = max((day for day in days if start <= day <= cutoff), default=None)
    if day is None:
        raise WorkbenchError("交易日历无已完成会话，请检查 Tushare 配置或指定 --end-date。")
    return day


def lake_futures(args):
    from research.lake.catalog import connect

    owner = ROOT.with_name("ashare-leader-rotation")
    config = owner if not (ROOT / ".env").is_file() and (owner / ".env").is_file() else ROOT
    client = TushareClient(config, request_interval=2.0)
    if not client.configured:
        raise WorkbenchError("请在环境变量或仓库 .env 中配置 TUSHARE_TOKEN 和 TUSHARE_HTTP_URL。")
    root = research_lake()
    client.cache = root / "cn_futures/provider_cache"
    end = args.end_date or latest_futures_session(client, datetime.now(poll.fs.CN))
    if args.start_date > end:
        raise WorkbenchError("期货起始日晚于结束日。")
    products = args.products or ",".join(PRESETS[args.preset])
    code = python_module("scripts.sync_cn_futures_lake", "--products", products, "--start-date",
                         args.start_date, "--end-date", end, "--mode", args.mode, "--resume")
    if not code:
        with forbid_http(), connect(root / "meta/catalog.duckdb", read_only=True) as conn:
            for dataset, day, details in conn.execute(
                "SELECT dataset, last_date, details_json FROM sync_watermarks "
                "WHERE starts_with(dataset, 'cn_futures/') ORDER BY dataset"
            ).fetchall():
                values = json.loads(details)
                print(f"{dataset}  水位 {day or '—'}  行数 {values.get('rows', 0)}  {values.get('status', '—')}")
    return code


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须为正整数")
    return number


def port_number(value):
    port = positive_int(value)
    if port > 65535:
        raise argparse.ArgumentTypeError("端口必须在 1 至 65535 之间")
    return port


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--runtime", type=Path, help="独立本地运行目录，默认 .docker_runtime/shadow")
    sub = cli.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("up")
    serve.add_argument("--port", type=port_number, default=8000)
    serve.add_argument("--no-build", action="store_true")
    serve.add_argument("--no-auto-refresh", action="store_true")
    refresh = sub.add_parser("sync")
    refresh.add_argument("--max-sessions", type=positive_int, default=15)
    refresh.add_argument("--skip-phase19", action="store_true")
    report = sub.add_parser("brief")
    report.add_argument("--capital", type=int, choices=(450000, 2000000), default=450000)
    report.add_argument("--json", action="store_true")
    for command, handler in ((serve, up), (refresh, sync), (report, brief)):
        command.add_argument("--runtime", type=Path, default=argparse.SUPPRESS)
        command.set_defaults(handler=handler)
    us = sub.add_parser("lake-us")
    us.add_argument("--provider", choices=("alpaca", "massive"), default="alpaca")
    us.add_argument("--start-date", type=date.fromisoformat, default=date(2020, 1, 2))
    us.add_argument("--end-date", type=date.fromisoformat)
    us.add_argument("--probe-days", type=positive_int, default=60)
    us.add_argument("--skip-study", action="store_true")
    us.add_argument("--is-end", type=date.fromisoformat, default=date(2024, 6, 28))
    us.add_argument("--frequency", choices=("monthly", "biweekly"), default="monthly")
    us.set_defaults(handler=lake_us)
    futures = sub.add_parser("lake-futures")
    futures.add_argument("--preset", choices=PRESETS, default="legacy8")
    futures.add_argument("--products", help="覆盖预设的逗号分隔品种代码")
    futures.add_argument("--start-date", type=date.fromisoformat, default=date(2019, 12, 25))
    futures.add_argument("--end-date", type=date.fromisoformat)
    futures.add_argument("--mode", choices=("auto", "daily", "range"), default="auto")
    futures.set_defaults(handler=lake_futures)
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        require_runtime_guard()
        return args.handler(args)
    except WorkbenchError as exc:
        print(str(exc), file=sys.stderr)
    except ModuleNotFoundError as exc:
        message = ("湖仓依赖不可用，请安装 requirements-lake.txt。"
                   if args.command.startswith("lake-") else f"本地 Python 依赖不可用（{type(exc).__name__}）。")
        print(message, file=sys.stderr)
    except Exception as exc:
        # Provider errors may carry secret-bearing URLs or request details.
        print(f"本地工作台命令失败（{type(exc).__name__}）。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
