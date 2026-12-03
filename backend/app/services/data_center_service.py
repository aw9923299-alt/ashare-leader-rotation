"""Isolated workers for the four allowlisted Data Center operations."""
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep
from uuid import UUID, uuid4

from deploy.local_docker import no_link
from research.pit import forward_session as fs

from ..config import ROOT, Settings
from ..phase23_schemas import DataCenterRun
from ..phase24_schemas import PHASE24_FUTURES, Phase24FuturesRun
from . import ops_service as ops
from .phase19_offline import forbid_http

ACTIVE = ("queued", "running")
START_TIMEOUT = timedelta(seconds=60)
STAGES = {
    "ashare_sync": ("追平 A 股主账本", "同步三柱 60/40 跨资产侧车",
                    "同步 Phase 19 硬数据（仓单/汇率/黄金）", "同步中证 800 零资金观察器"),
    "lake_us_sync": ("核验美股常规交易日", "窄窗探路", "拉取美股 SIP 分钟线", "同步拆合股与分红事件",
                     "重建 DuckDB PIT 复权基底", "数据断层质检"),
    "lake_us_study": ("加载 DuckDB 行情切片", "回放 4 组策略与通道摩擦",
                      "执行 200 次块配对置换检验", "写出报告与裁决"),
    "lake_futures_sync": ("核验期货交易日", "拉取 6 交易所合约主档", "按日同步期货行情与仓单",
                          "按区间同步期货行情", "按区间同步仓单",
                          "生成无未来函数主力换月表", "聚合仓单去库指标"),
}
STAGES[PHASE24_FUTURES] = STAGES["lake_futures_sync"]


class InvalidRuntime(RuntimeError):
    pass


class RunFailure(RuntimeError):
    pass


def lake_root():
    return Path(os.environ.get("ASHARE_LAKE_DIR", ROOT / "data/lake")).absolute()


def checked_path(path):
    for part in (path, *path.parents):
        no_link(part)
    if path != path.resolve():
        raise InvalidRuntime("需要独立的本地规范路径")
    return path


def run_dir(settings):
    return checked_path(settings.shadow_dir / "ops/data-center")


def check_writable_runtime(settings, domain):
    folder = run_dir(settings)
    if settings.api_read_only or any(part.name.casefold() == "reports" for part in folder.parents):
        raise InvalidRuntime("任务需要独立运行目录")
    if settings.ops_lock.parent != folder.parent:
        raise InvalidRuntime("A 股任务锁必须位于独立运行目录")
    if domain == "ashare":
        from scripts.poll_local_shadow import refresh_destination

        refresh_destination(settings)
    else:
        lake = checked_path(lake_root())
        if any(part.name.casefold() in {"reports", "phase7a_service_shadow"} for part in (lake, *lake.parents)):
            raise InvalidRuntime("研究湖不能位于签发报告目录")
        checked_path(lake / "meta/catalog.duckdb")
        checked_path(lake / "meta/catalog.duckdb.wal")


def artifact(settings, run_id, suffix):
    return checked_path(run_dir(settings) / f"{run_id}.{suffix}")


def load_run(settings, run_id):
    data = fs.load(artifact(settings, run_id, "json"))
    model = Phase24FuturesRun if isinstance(data, dict) and data.get("task_type") == PHASE24_FUTURES else DataCenterRun
    return model.model_validate(data)


def save_run(settings, run):
    path = artifact(settings, run.id, "json")
    value = run.model_dump(mode="json")
    for attempt in range(5):
        try:
            fs.write(path, value)
            return run
        except PermissionError:
            if os.name != "nt" or attempt == 4:
                raise
            sleep(0.025)


def append_log(settings, run_id, text):
    line = f"{ops.now().isoformat(timespec='seconds')} {text}\n".encode()
    with artifact(settings, run_id, "log").open("ab") as stream:
        stream.write(line)


def domain_for(task_type):
    return "ashare" if task_type == "ashare_sync" else "lake"


def domain_lock(settings, domain):
    return checked_path(settings.ops_lock if domain == "ashare" else lake_root() / ".lake_ops.lock")


def held(path):
    if path.is_file():
        try:
            with ops.lock(path):
                return False
        except ops.Busy:
            return True
    return False


def elapsed(run, stamp):
    return round(max(0, (stamp - (run.started_at or run.created_at)).total_seconds()), 1)


def finish(settings, run, state, message, code=None, summary=None):
    stamp = ops.now()
    run.state, run.finished_at, run.exit_code = state, stamp, code
    run.elapsed_seconds, run.message = elapsed(run, stamp), message
    if state == "succeeded":
        run.progress_pct, run.stage = 100, "已完成"
    run.result_summary = summary
    append_log(settings, run.id, message)
    return save_run(settings, run)


@contextmanager
def coordination(settings):
    with ops.lock(checked_path(run_dir(settings) / ".runs.lock"), wait=True):
        yield


def reconcile_locked(settings, *, process_exit=None):
    result = []
    stamp = ops.now()
    for path in sorted(run_dir(settings).glob("*.json")):
        try:
            run = load_run(settings, UUID(path.stem))
        except (OSError, ValueError, RuntimeError):
            continue
        if run.state in ACTIVE:
            age = stamp - run.created_at
            exited = process_exit is not None and process_exit[0] == run.id
            stopping = artifact(settings, run.id, "cancel").is_file()
            if (exited or stopping or run.state == "running" or age > START_TIMEOUT) and not held(
                    artifact(settings, run.id, "worker.lock")):
                run = finish(settings, run, "cancelled" if stopping else "interrupted",
                             "任务已中止，可以续传" if stopping else "工作进程已退出，任务中断",
                             process_exit[1] if exited else None)
            else:
                run.elapsed_seconds = elapsed(run, stamp)
        result.append(run)
    return sorted(result, key=lambda run: run.created_at, reverse=True)


def reconcile_runs(settings, *, process_exit=None):
    if not run_dir(settings).is_dir():
        return []
    with coordination(settings):
        return reconcile_locked(settings, process_exit=process_exit)


def get_run(settings, run_id):
    for run in reconcile_runs(settings):
        if run.id == run_id:
            return run
    raise FileNotFoundError("run not found")


def active_locks(settings):
    active = {domain_for(r.task_type) for r in reconcile_runs(settings) if r.state in ACTIVE}
    return {f"{domain}_busy": domain in active or held(domain_lock(settings, domain))
            for domain in ("ashare", "lake")}


def worker_env(settings):
    return os.environ | {
        "PHASE7A_DIR": str(settings.shadow_dir), "PHASE7A_DB": str(settings.database),
        "PHASE7A_REPORTS": str(settings.reports_dir), "PHASE7A_ENGINE_LOCK": str(settings.engine_lock),
        "PHASE7A_MANIFEST": str(settings.manifest), "PHASE7A_OPS_LOCK": str(settings.ops_lock),
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
    }


def drain_worker(settings, run_id, proc):
    # Treat subprocess text as untrusted. Pipeline events use the separate structured log.
    with proc.stdout as stream:
        announced = False
        for _ in iter(lambda: stream.read1(8192), b""):
            if not announced:
                with suppress(OSError, RuntimeError):
                    append_log(settings, run_id, "工作进程的非结构化输出已过滤")
                announced = True
    proc.wait()
    with suppress(OSError, RuntimeError):
        reconcile_runs(settings, process_exit=(run_id, proc.returncode))


def start_run(settings, payload):
    domain = domain_for(payload.task_type)
    check_writable_runtime(settings, domain)
    with coordination(settings):
        runs = reconcile_locked(settings)
        if any(run.state in ACTIVE and domain_for(run.task_type) == domain for run in runs):
            raise ops.Busy("同域已有数据中心任务")
        if domain == "ashare":
            with ops.lock(checked_path(ops.queue_lock(settings))):
                if any(job.state in ACTIVE for job in ops.reconcile(settings)):
                    raise ops.Busy("A 股已有运维任务")
                with ops.lock(domain_lock(settings, domain)):
                    pass
        else:
            with ops.lock(domain_lock(settings, domain)):
                pass
        model = Phase24FuturesRun if payload.task_type == PHASE24_FUTURES else DataCenterRun
        run = save_run(settings, model(
            id=uuid4(), request=payload, task_type=payload.task_type, state="queued",
            created_at=ops.now(), stage="排队", message="已接收任务"))
        append_log(settings, run.id, "已接收任务")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", "-m", "backend.app.services.data_center_service", str(run.id)],
                cwd=ROOT, env=worker_env(settings), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
                creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0,
            )
        except OSError:
            return finish(settings, run, "failed", "无法启动工作进程", 1)
        run.pid = proc.pid
        save_run(settings, run)
        Thread(target=drain_worker, args=(settings, run.id, proc), daemon=True).start()
        return run


def read_log(settings, run_id, max_bytes):
    get_run(settings, run_id)
    path = artifact(settings, run_id, "log")
    if not path.is_file():
        return {"id": run_id, "text": "", "truncated": False}
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - max_bytes))
        return {"id": run_id, "text": stream.read(max_bytes).decode("utf-8", errors="replace"),
                "truncated": size > max_bytes}


def cancel_run(settings, run_id, *, legacy_only=False):
    if not run_dir(settings).is_dir():
        raise FileNotFoundError("run not found")
    with coordination(settings):
        run = next((r for r in reconcile_locked(settings) if r.id == run_id), None)
        if run is None or legacy_only and isinstance(run, Phase24FuturesRun):
            raise FileNotFoundError("run not found")
        check_writable_runtime(settings, domain_for(run.task_type))
        if run.state not in ACTIVE:
            raise ops.Busy("只有排队或运行中的任务可以中止")
        flag = artifact(settings, run.id, "cancel")
        if not flag.exists():
            fs.write(flag, {"requested": True})
            append_log(settings, run.id, "收到中止请求")
        if run.state == "queued":
            return finish(settings, run, "cancelled", "已中止排队任务")
    # The worker kills its own process tree and releases its OS lock.
    for _ in range(20):
        run = get_run(settings, run_id)
        if run.state not in ACTIVE:
            break
        sleep(0.05)
    return run


def watch_cancel(flag, done):
    while not done.wait(0.15):
        if not flag.is_file():
            continue
        if os.name == "nt":
            subprocess.run(["taskkill.exe", "/PID", str(os.getpid()), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False)
        elif os.getpgrp() == os.getpid():
            os.killpg(os.getpgrp(), signal.SIGTERM)
        os._exit(2)


def reporter(settings, run):
    names = STAGES[run.task_type]
    if run.task_type == "lake_us_sync" and run.request.run_study:
        names += STAGES["lake_us_study"]

    def report(stage, completed, total, message, extra=None):
        index = names.index(stage)
        run.stage, run.message = stage, message
        run.completed_units, run.total_units = completed, total
        run.current_item = (extra or {}).get("current_item")
        fraction = min(1, completed / total) if total else 1
        run.progress_pct = round(min(99, max(run.progress_pct, 100 * (index + fraction) / len(names))), 1)
        run.elapsed_seconds = elapsed(run, ops.now())
        save_run(settings, run)
        item = f" · {run.current_item}" if run.current_item else ""
        append_log(settings, run.id, f"{stage} · {completed}/{total} · {message}{item}")

    return report


def credential_root():
    owner = ROOT.with_name("ashare-leader-rotation")
    return owner if not (ROOT / ".env").is_file() and (owner / ".env").is_file() else ROOT


@contextmanager
def local_catalog(root):
    from research.lake.catalog import connect, literal

    catalog = checked_path(root / "meta/catalog.duckdb")
    with connect(catalog, read_only=True) as conn:
        conn.execute(f"SET allowed_directories = [{literal(root.as_posix())}]")
        conn.execute("SET enable_external_access = false")
        yield conn


def run_study(root, request, run_id, progress, *, end=None, execution=None):
    from research.us_equity.binance_stocks_backtest import dec
    from scripts.run_phase21_us_etf_study import study

    output = checked_path(root / "studies" / str(run_id))
    with forbid_http() as audit, local_catalog(root) as conn:
        end = end or request.end_date or conn.execute(
            "SELECT max(trading_date) FROM v_us_selected_1d WHERE symbol='SPY'").fetchone()[0]
        if end is None:
            raise RunFailure("研究湖尚无可用美股日线")
        result = study(conn, output, request.start_date, request.is_end, end,
                       execution or request.execution, request.frequency, dec(request.dividend_tax),
                       on_progress=progress)
        if audit["market_http_requests"]:
            raise RunFailure("离线研究出现网络调用")
    return {"verdict": result["status"], "execution_granularity": result["execution_granularity"],
            "observations": result["observations"]}


def sync_us(root, request, run_id, progress):
    from research.lake.catalog import connect
    from research.lake.credentials import local_credentials
    from research.lake.us_equity_sync import synchronize_us
    from research.lake.us_providers import Alpaca, Massive
    from scripts.local_workbench import latest_us_session, validate_probe

    keys = ("ALPACA_API_KEY", "ALPACA_API_SECRET") if request.provider == "alpaca" else ("MASSIVE_API_KEY",)
    credentials = local_credentials(ROOT, keys)
    if not all(credentials[k].strip() for k in keys):
        raise RunFailure("美股数据源凭据未配置")
    provider = (Alpaca(*(credentials[k] for k in keys)) if request.provider == "alpaca"
                else Massive(credentials[keys[0]]))
    stage = "核验美股常规交易日"
    progress(stage, 0, 1, "核验数据范围")
    end = request.end_date or latest_us_session(provider, ops.now())
    if request.start_date > end or request.run_study and not request.is_end < end:
        raise RunFailure("行情区间或样本内外切分无效")
    progress(stage, 1, 1, "已确定同步截止日", {"current_item": str(end)})
    if request.probe_days:
        left = max(request.start_date, end - timedelta(days=request.probe_days - 1))
        stage = "窄窗探路"
        progress(stage, 0, 1, "核验数据权限与常规盘覆盖", {"current_item": f"{left} 至 {end}"})
        with TemporaryDirectory(prefix="ashare-us-probe-") as name:
            probe = Path(name)
            _, findings = synchronize_us(probe, provider, request.symbols, left, end, request.timeframe)
            if findings:
                raise RunFailure("窄窗质检出现价格断层")
            catalog = probe / "meta/catalog.duckdb"
            if request.timeframe != "1d":
                validate_probe(catalog, request.symbols, left, end, provider.name)
            else:
                with forbid_http(), connect(catalog, read_only=True) as conn:
                    coverage = conn.execute(
                        "SELECT DISTINCT symbol FROM v_us_selected_1d WHERE trading_date BETWEEN ? AND ?",
                        [left, end]).fetchall()
                if set(request.symbols) - {row[0] for row in coverage}:
                    raise RunFailure("窄窗探路缺少常规盘日线")
        progress(stage, 1, 1, "窄窗探路通过")
    counts, findings = synchronize_us(root, provider, request.symbols, request.start_date, end, request.timeframe,
                                      resume=True, on_progress=progress)
    if findings:
        raise RunFailure("美股湖质检发现价格断层，请核对源数据")
    if request.run_study:
        counts.update(run_study(root, request, run_id, progress, end=end,
                                execution="daily_proxy" if request.timeframe == "1d" else "minute"))
    return counts


def execute_task(settings, run, progress):
    request = run.request
    if request.task_type == "ashare_sync":
        from scripts.poll_local_shadow import refresh_cycle
        from tushare_client import local_settings

        if credential_root() != ROOT:
            for key, value in local_settings(credential_root()).items():
                if value:
                    os.environ.setdefault(key, value)
        result = refresh_cycle(settings, datetime.now(fs.CN), max_sessions=request.max_sessions,
                               skip_phase19=request.skip_phase19, on_progress=progress)
        if result["state"] == "already_running":
            raise RunFailure("同域已有 A 股运维任务")
        if result["state"] == "failed":
            raise RunFailure("A 股追平失败，请查看运行状态")
        return {"state": result["state"], "latest_session": result.get("latest_session"),
                "updated_count": len(result.get("updated_sessions", []))}
    root = lake_root()
    with ops.lock(domain_lock(settings, "lake")):
        if request.task_type == "lake_us_study":
            return run_study(root, request, run.id, progress)
        if request.task_type == "lake_us_sync":
            return sync_us(root, request, run.id, progress)
        from research.lake.cn_futures import synchronize
        from scripts.local_workbench import latest_futures_session
        from tushare_client import TushareClient

        client = TushareClient(credential_root(), request_interval=2.0)
        if not client.configured:
            raise RunFailure("Tushare 凭据未配置")
        client.cache = root / "cn_futures/provider_cache"
        stage = "核验期货交易日"
        progress(stage, 0, 1, "核验数据范围")
        end = request.end_date or latest_futures_session(client, ops.now())
        if request.start_date > end:
            raise RunFailure("期货同步区间无效")
        progress(stage, 1, 1, "已确定同步截止日", {"current_item": str(end)})
        return synchronize(root, client, request.products, request.start_date, end, resume=True, on_progress=progress)


def work(settings, run_id):
    with coordination(settings):
        run = load_run(settings, run_id)
        if run.state != "queued":
            return 1
        check_writable_runtime(settings, domain_for(run.task_type))
        lifetime = ops.lock(artifact(settings, run_id, "worker.lock"))
        lifetime.__enter__()
        try:
            # On Windows the interpreter may be started through a venv redirector.
            run.pid = os.getpid()
            run.state, run.started_at = "running", ops.now()
            run.stage, run.message = "启动", "工作进程已启动"
            save_run(settings, run)
            append_log(settings, run_id, run.message)
        except BaseException:
            lifetime.__exit__(None, None, None)
            raise
    done = Event()
    flag = artifact(settings, run_id, "cancel")
    watcher = Thread(target=watch_cancel, args=(flag, done), daemon=True)
    watcher.start()
    state, code, message, summary = "failed", 1, "任务失败", None
    try:
        summary = execute_task(settings, run, reporter(settings, run))
        state, code, message = "succeeded", 0, {
            "pending_upstream_publication": "本轮追平完成，仍有日包待上游发布",
            "limit_reached": "达到本轮追平上限，可继续运行",
        }.get(summary.get("state"), "任务已完成")
    except ImportError:
        message = "研究湖依赖未安装，请安装 requirements-lake.txt"
    except ops.Busy:
        message = "同域任务占用运行锁"
    except RunFailure as exc:
        # RunFailure is constructed only from fixed application messages.
        message = str(exc)
    except Exception as exc:
        name = type(exc).__name__
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
            message = f"任务失败（{name}）"
    finally:
        done.set()
        try:
            with coordination(settings):
                if flag.is_file():
                    state, code, message, summary = "cancelled", 2, "任务已中止，可以续传", None
                finish(settings, run, state, message, code, summary)
        finally:
            lifetime.__exit__(None, None, None)
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(work(Settings.from_env(), UUID(sys.argv[1])))
    except Exception:
        # Never echo a provider error, environment value or filesystem payload.
        raise SystemExit(1) from None
