from typing import Literal

from fastapi import APIRouter, Request

from ..phase12_schemas import AccuracyReport
from ..schemas import Capital
from ..services.audit_service import accuracy

router = APIRouter(prefix="/audit", tags=["Audit"])


@router.get("/accuracy", response_model=AccuracyReport, operation_id="getForecastAccuracy", summary="预测准确度复盘")
def forecast_accuracy(request: Request, scope: Literal["all", "historical", "live"] = "all",
                      capital_rmb: Capital = Capital.MAIN):
    return accuracy(request.app.state.settings, scope, int(capital_rmb))
