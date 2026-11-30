from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class SidecarSyncStatus(BaseModel):
    state: Literal["not_run", "synced", "pending", "failed"]
    latest_session: str | None = None
    last_verified_day: str | None = None
    checked_at: str | None = None
    market_http_requests: int | None = None
    macro_target_changed: bool = False
    reason: str | None = None


class ExecutionGuardItem(BaseModel):
    symbol: str
    side: Literal["BUY", "SELL", "HOLD"]
    last_price: float | None
    prev_close: float | None
    open_gap_pct: float | None
    intraday_vwap: float | None
    vwap_bias_pct: float | None
    bid1: float | None
    ask1: float | None
    spread_bp: float | None
    tick_impact_bp: float | None
    limit_up_distance_pct: float | None
    guard_level: Literal["CHASE_WARN", "LIMIT_LOCKED", "LIMIT_OPTIMAL", "UNAVAILABLE"]
    advice_text: str
    recommended_limit_low: float | None
    recommended_limit_high: float | None


class ExecutionGuardResponse(BaseModel):
    status: Literal["disabled", "market_closed", "degraded", "live"]
    is_intraday_estimate: Literal[True]
    market_http_requests: int
    as_of: datetime | None = None
    items: list[ExecutionGuardItem]
