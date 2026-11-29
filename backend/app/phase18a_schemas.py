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
