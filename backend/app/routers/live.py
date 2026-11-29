from fastapi import APIRouter, Request

from ..phase12_schemas import LiveSnapshot
from ..schemas import Capital

router = APIRouter(prefix="/live", tags=["Live"])


@router.get("/snapshot", response_model=LiveSnapshot, operation_id="getLiveSnapshot", summary="盘中报价与估算浮盈")
def snapshot(request: Request, capital_rmb: Capital = Capital.MAIN):
    return request.app.state.live_quotes.snapshot(capital_rmb)
