"""Additive schema for the read-only position overheat hint."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

OverheatLockLevel = Literal["overheated", "warming", "normal", "unavailable"]


class OverheatLockHint(BaseModel):
    level: OverheatLockLevel
    label: str
    as_of: date | None = None
    bias_20d_pct: float | None = None
    rsi_14: float | None = Field(default=None, ge=0, le=100)
    ret_10d_pct: float | None = None
    ma10_trailing_price: float | None = Field(default=None, gt=0)
    bias_threshold_pct: float = 8.0
    rsi_threshold: float = 74.0
    headline: str
    boundary_note: str
