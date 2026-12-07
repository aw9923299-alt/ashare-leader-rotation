from datetime import date
from typing import Literal

from pydantic import BaseModel

PillarRoute = Literal["THREE_PILLAR_60_40", "THREE_PILLAR_50_50", "MACRO_GNB_SHARPE_INVVOL"]
V3Route = Literal["THREE_PILLAR_V3"]


class PillarAnchor(BaseModel):
    first: date
    last: date
    sessions: int
    cagr_pct: float
    max_dd_pct: float
    calmar: float
    top_industry_max_pct: float | None
    etf_hit_rate_pct: float | None


class PillarLine(BaseModel):
    route: PillarRoute
    risk_label: str
    status: Literal["observing", "pending_sidecar_sync", "awaiting_local_replay"]
    as_of: date | None
    nav_cents: int | None
    cumulative_return_pct: float | None
    max_drawdown_pct: float | None
    forward_sessions: int | None
    anchors: dict[Literal["W1", "OOS", "STRESS_2018"], PillarAnchor]


class V3PillarAnchor(PillarAnchor):
    net_return_pct: float


class AttackTargetComparison(BaseModel):
    signal_day: date
    intended_opening_day: date
    primary_codes: list[str]
    v3_codes: list[str]


class V3PillarLine(PillarLine):
    route: V3Route
    anchors: dict[Literal["IS", "OOS", "W_Bear"], V3PillarAnchor]
    weak_bond_active: bool | None
    attack_target_comparison: AttackTargetComparison | None


class MacroAllocation(BaseModel):
    code: str
    name: str
    weight_pct: float
    mom_240_ex20_pct: float | None
    vol_60d_pct: float | None
    sharpe_mom: float | None
    as_of: date


class SidecarCoverage(BaseModel):
    code: str
    latest_verified_day: date


class ReferenceOrder(BaseModel):
    code: str
    name: str
    leg: Literal["E4M", "MACRO_GNB_SHARPE_INVVOL"]
    asset: Literal["stock", "etf"]
    reference_price_rmb: float
    current_shares: int
    target_shares: int
    shares_delta: int


class ReferenceTicket(BaseModel):
    route: PillarRoute
    label: str
    status: Literal["pending_sidecar_sync", "no_orders_due", "ready"]
    as_of: date
    opening_day: date | None
    items: list[ReferenceOrder]
    qdii_premium_notice: str | None


class V3ReferenceTicket(ReferenceTicket):
    route: V3Route
    weak_bond_active: bool | None
    attack_target_comparison: AttackTargetComparison | None
    next_open_attack_target_comparison: AttackTargetComparison | None


class PillarFriction(BaseModel):
    level: Literal["L3"]
    etf_min_slippage_rmb: float
    adv_cap_pct: float
    etf_stamp_tax_pct: float
    etf_transfer_fee_pct: float
    etf_dividend_tax_pct: float
    annual_transfer_fee_bp_per_side: float


class PillarPoint(BaseModel):
    route: Literal["THREE_PILLAR_60_40", "THREE_PILLAR_50_50", "MACRO_GNB_SHARPE_INVVOL", "THREE_PILLAR_V3"]
    day: date
    nav_cents: int
    cash_cents: int


class ThreePillar(BaseModel):
    primary_key: Literal["THREE_PILLAR_60_40"]
    low_vol_key: Literal["THREE_PILLAR_50_50"]
    macro_key: Literal["MACRO_GNB_SHARPE_INVVOL"]
    v3_key: V3Route
    xasset_quotes_status: Literal["pending_sidecar_sync", "synced"]
    xasset_quotes_as_of: date
    etf_coverage: list[SidecarCoverage]
    lines: list[PillarLine | V3PillarLine]
    macro_allocations: list[MacroAllocation]
    next_monthly_rebalance_day: date | None
    qdii_premium_notice: str | None
    reference_tickets: list[ReferenceTicket | V3ReferenceTicket]
    friction: PillarFriction
    points: list[PillarPoint] = []


class MacroForecastResult(BaseModel):
    day: date
    due_day: date | None
    status: Literal["pending_maturity", "matured", "data_unavailable"]
    target_weights_pct: dict[str, float]
    month_return_pct: float | None
    month_excess_pp: float | None
    won: bool | None


class MacroAccuracy(BaseModel):
    route: Literal["MACRO_GNB_SHARPE_INVVOL"]
    w1_hit_rate_pct: float
    oos_hit_rate_pct: float
    live_hit_rate_pct: float | None
    matured_count: int
    records: list[MacroForecastResult]
