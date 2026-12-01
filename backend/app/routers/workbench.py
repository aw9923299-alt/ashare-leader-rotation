from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request

from .. import phase17_schemas as s
from ..phase18a_schemas import ExecutionGuardResponse
from ..phase19_schemas import Csi800ObserverSnapshot, HardDataSnapshot
from ..phase22_schemas import PoolExtremesScanResponse
from ..schemas import Error
from ..services import wallet_service as wallet
from ..services import workbench_service as service
from ..services import csi800_observer_service, hard_data_service
from ..services.phase19_offline import forbid_http
from ..workbench_schemas import WalletMutation
from .ops import require_writable, validate_write_origin

router = APIRouter(prefix="/workbench", tags=["Personal Workbench"])
Sort = Literal["market_value_rmb", "weight_of_total_pct", "quant_score", "unrealized_pnl_rmb", "symbol"]


@router.get("/extremes-scan", response_model=PoolExtremesScanResponse, operation_id="getWorkbenchExtremesScan",
            summary="读取沪深 300 剔除科创全池顶底与板块共振雷达")
def extremes_scan(request: Request):
    with forbid_http() as audit:
        result = service.extremes_scan(request.app.state.settings)
        return dict(result, market_http_requests=audit["market_http_requests"])


@router.get("/hard-data", response_model=HardDataSnapshot, operation_id="getWorkbenchHardData",
            summary="读取仓单、离岸汇率和上金所现货金")
def hard_data(request: Request):
    with forbid_http():
        return hard_data_service.snapshot(request.app.state.settings)


@router.get("/observers/csi800-lvv", response_model=Csi800ObserverSnapshot, operation_id="getCsi800LvvObserver",
            summary="读取中证 800 零资金前瞻观察")
def csi800_observer(request: Request):
    with forbid_http():
        return csi800_observer_service.snapshot(request.app.state.settings)


@router.get("/execution-guard", response_model=ExecutionGuardResponse, operation_id="getExecutionGuard",
            summary="个人计划与影子试算的盘中执行护栏")
def execution_guard(request: Request):
    return request.app.state.execution_guard.snapshot()


def write_guard(request: Request, x_shadow_ops: Annotated[str | None, Header()] = None):
    validate_write_origin(request, x_shadow_ops)


writes = [Depends(require_writable), Depends(write_guard)]
write_errors = {403: {"model": Error}, 404: {"model": Error}, 409: {"model": Error}}


@router.get("/overview", response_model=s.WorkbenchOverview, operation_id="getWorkbenchOverview", summary="多资产工作台总览")
def overview(request: Request, scope: s.AssetScope = "all"):
    return service.overview(request.app.state.settings, scope)


@router.get("/positions", response_model=s.WorkbenchPositionsResponse, operation_id="getWorkbenchPositions", summary="查询个人持仓")
def positions(request: Request, scope: s.AssetScope = "all", sort_by: Sort = "market_value_rmb"):
    return service.positions(request.app.state.settings, scope, sort_by)


@router.get("/positions/{symbol}/analysis", response_model=s.PositionAnalysisDetail, operation_id="getPositionAnalysis",
            summary="持仓五维体检与替代标的", responses={404: {"model": Error}})
def position_analysis(request: Request, symbol: s.UnifiedSymbol, direction: s.PositionDirection = "LONG"):
    with forbid_http():
        return service.position_analysis(request.app.state.settings, symbol, direction)


@router.post("/positions/what-if", response_model=s.WhatIfResult, operation_id="simulateWhatIf",
             summary="内存试算仓位变动", responses={404: {"model": Error}, 409: {"model": Error}})
def what_if(request: Request, payload: s.WhatIfRequest):
    return service.simulate_what_if(request.app.state.settings, payload)


@router.patch("/positions/{symbol}/cost", response_model=WalletMutation, operation_id="patchPositionCost",
              summary="更新最新持仓成本", dependencies=writes, responses=write_errors)
def patch_cost(request: Request, symbol: s.UnifiedSymbol, payload: s.PatchPositionCostInput):
    return wallet.patch_position_cost(request.app.state.settings, symbol, payload.avg_cost, payload.direction)


@router.post("/futures/snapshot", response_model=WalletMutation, operation_id="saveFuturesSnapshot",
             summary="录入期货权益与持仓快照", dependencies=writes, responses=write_errors)
def save_futures(request: Request, payload: s.FuturesSnapshotInput):
    return wallet.save_futures_snapshot(request.app.state.settings, payload)


@router.get("/recommendations", response_model=s.RecommendationsResponse, operation_id="getModelRecommendations",
            summary="模型推荐与个人资金测算")
def recommendations(request: Request, scope: s.AssetScope = "all"):
    with forbid_http():
        return service.recommendations(request.app.state.settings, scope)


@router.get("/plans", response_model=list[s.TradePlanItem], operation_id="listTradePlans", summary="查询个人交易计划")
def plans(request: Request, scope: s.AssetScope = "all", status: s.PlanStatus | None = None):
    return wallet.list_trade_plans(request.app.state.settings, scope, status)


@router.post("/plans", response_model=s.TradePlanItem, status_code=201, operation_id="createTradePlan",
             summary="新建交易计划", dependencies=writes, responses=write_errors)
def create_plan(request: Request, payload: s.TradePlanCreate):
    return wallet.create_trade_plan(request.app.state.settings, payload)


@router.patch("/plans/{plan_id}", response_model=s.TradePlanItem, operation_id="updateTradePlan",
              summary="更新、核对或取消交易计划", dependencies=writes, responses=write_errors)
def update_plan(request: Request, plan_id: UUID, payload: s.TradePlanUpdate):
    return wallet.update_trade_plan(request.app.state.settings, plan_id, payload)


@router.post("/plans/{plan_id}/execute", response_model=s.TradePlanItem, operation_id="executeTradePlan",
             summary="记录成交并原子同步钱包", dependencies=writes, responses=write_errors)
def execute_plan(request: Request, plan_id: UUID, payload: s.TradePlanExecute):
    return wallet.execute_trade_plan(request.app.state.settings, plan_id, payload)
