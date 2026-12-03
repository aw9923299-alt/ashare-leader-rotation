"""Data Center endpoints. All read requests are local and offline."""
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from ..phase23_schemas import DataCenterLogs, DataCenterOverview, DataCenterRequest, DataCenterRun
from ..phase24_schemas import Phase24FuturesRequest, Phase24FuturesRun
from ..schemas import Error
from ..services import data_center_read, data_center_service as runner
from ..services.ops_service import Busy
from ..services.phase19_offline import forbid_http
from .ops import require_writable, validate_write_origin

router = APIRouter(prefix="/data-center", tags=["Data Center"])
WRITES = {403: {"model": Error}, 409: {"model": Error}}
NOT_FOUND = {404: {"model": Error}}


def authorize_write(request: Request, x_shadow_ops: str | None = Header(None)):
    validate_write_origin(request, x_shadow_ops or "")


def read_offline(read, *args):
    with forbid_http() as audit:
        result = read(*args)
    if audit["market_http_requests"]:
        raise HTTPException(503, "数据中心读取需要本地数据")
    return result


@router.get("/overview", response_model=DataCenterOverview, operation_id="getDataCenterOverview",
            summary="数据中心环境、A 股简报与本地研究湖概览")
def overview(request: Request):
    return read_offline(data_center_read.overview, request.app.state.settings)


@router.post("/runs", response_model=DataCenterRun, status_code=202, operation_id="startDataCenterRun",
             summary="提交受控数据任务", responses=WRITES,
             dependencies=[Depends(require_writable), Depends(authorize_write)])
def start(payload: DataCenterRequest, request: Request):
    try:
        return runner.start_run(request.app.state.settings, payload)
    except Busy:
        raise
    except RuntimeError as exc:
        raise HTTPException(403, "数据中心需要有效的独立运行目录") from exc


@router.get("/runs", response_model=list[DataCenterRun], operation_id="listDataCenterRuns", summary="近期数据任务")
def runs(request: Request, limit: int = Query(30, ge=1, le=100)):
    return [run for run in read_offline(runner.reconcile_runs, request.app.state.settings)
            if not isinstance(run, Phase24FuturesRun)][:limit]


@router.get("/runs/{run_id}", response_model=DataCenterRun, operation_id="getDataCenterRun",
            summary="数据任务实时状态", responses=NOT_FOUND)
def get_run(run_id: UUID, request: Request):
    try:
        run = read_offline(runner.get_run, request.app.state.settings, run_id)
        if isinstance(run, Phase24FuturesRun):
            raise FileNotFoundError("use the Phase 24 data center")
        return run
    except FileNotFoundError as exc:
        raise HTTPException(404, "数据任务不存在") from exc


@router.get("/runs/{run_id}/logs", response_model=DataCenterLogs, operation_id="getDataCenterRunLogs",
            summary="读取数据任务日志尾部", responses=NOT_FOUND)
def logs(run_id: UUID, request: Request, max_bytes: int = Query(32768, ge=256, le=262144)):
    try:
        return read_offline(runner.read_log, request.app.state.settings, run_id, max_bytes)
    except FileNotFoundError as exc:
        raise HTTPException(404, "数据任务不存在") from exc


@router.post("/runs/{run_id}/cancel", response_model=DataCenterRun, operation_id="cancelDataCenterRun",
             summary="中止可续传的数据任务", responses=WRITES | NOT_FOUND,
             dependencies=[Depends(require_writable), Depends(authorize_write)])
def cancel(run_id: UUID, request: Request):
    return cancel_job(run_id, request, legacy_only=True)


def cancel_job(run_id, request, *, legacy_only=False):
    try:
        return runner.cancel_run(request.app.state.settings, run_id, legacy_only=legacy_only)
    except FileNotFoundError as exc:
        raise HTTPException(404, "数据任务不存在") from exc
    except Busy:
        raise
    except RuntimeError as exc:
        raise HTTPException(403, "数据中心需要有效的独立运行目录") from exc


@router.post("/phase24/runs", response_model=Phase24FuturesRun, status_code=202, operation_id="startPhase24FuturesRun",
             responses=WRITES, dependencies=[Depends(require_writable), Depends(authorize_write)])
def start_phase24(payload: Phase24FuturesRequest, request: Request):
    return start(payload, request)


@router.get("/phase24/runs", response_model=list[DataCenterRun | Phase24FuturesRun], operation_id="listPhase24DataRuns")
def phase24_runs(request: Request, limit: int = Query(30, ge=1, le=100)):
    return read_offline(runner.reconcile_runs, request.app.state.settings)[:limit]


@router.get("/phase24/runs/{run_id}", response_model=DataCenterRun | Phase24FuturesRun,
            operation_id="getPhase24DataRun", responses=NOT_FOUND)
def phase24_run(run_id: UUID, request: Request):
    try:
        return read_offline(runner.get_run, request.app.state.settings, run_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "数据任务不存在") from exc


@router.post("/phase24/runs/{run_id}/cancel", response_model=DataCenterRun | Phase24FuturesRun,
             operation_id="cancelPhase24DataRun", responses=WRITES | NOT_FOUND,
             dependencies=[Depends(require_writable), Depends(authorize_write)])
def cancel_phase24(run_id: UUID, request: Request):
    return cancel_job(run_id, request)
