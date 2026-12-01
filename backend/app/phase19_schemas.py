"""Additive read models for the Phase 19 workbench."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

ExtremesZone = Literal["overheated", "warming", "normal", "cooling", "oversold", "oversold_strict", "unavailable"]
ExtremesSide = Literal["top", "bottom", "neutral", "unavailable"]


class ExtremesRadarHint(BaseModel):
    zone: ExtremesZone
    side: ExtremesSide
    label: str
    as_of: date | None = None
    bias_20d_pct: float | None = None
    rsi_14: float | None = Field(default=None, ge=0, le=100)
    ret_10d_pct: float | None = None
    ma10_trailing_price: float | None = Field(default=None, gt=0)
    top_bias_threshold_pct: float = 8.0
    top_rsi_threshold: float = 70.0
    bottom_bias_threshold_pct: float = -6.0
    bottom_rsi_threshold: float = 35.0
    strict_bottom_bias_pct: float = -8.0
    strict_bottom_rsi: float = 32.0
    headline: str
    boundary_note: str
