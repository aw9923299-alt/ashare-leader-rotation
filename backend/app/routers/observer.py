from fastapi import APIRouter, Request

from ..phase12_schemas import ObserverNav, ObserverSummary
from ..schemas import Capital
from ..services import observer_service

router = APIRouter(prefix="/observer", tags=["Observer"])


@router.get("/summary", response_model=ObserverSummary, operation_id="getObserverSummary",
            summary="下一代减震器观察盘与行业限仓对比")
def summary(request: Request, capital_rmb: Capital = Capital.MAIN):
    return observer_service.summary(request.app.state.settings, int(capital_rmb))


@router.get("/nav", response_model=ObserverNav, operation_id="getObserverNav",
            summary="已入账观察盘的逐日净值")
def nav(request: Request, capital_rmb: Capital = Capital.MAIN):
    return observer_service.nav(request.app.state.settings, int(capital_rmb))
