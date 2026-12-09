"""Additive API models for the data center."""
from datetime import date, datetime
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StringConstraints, model_validator


DataTaskType = Literal["ashare_sync", "lake_us_sync", "lake_us_study", "lake_futures_sync"]
RunState = Literal["queued", "running", "succeeded", "failed", "interrupted", "cancelled"]
Frequency = Literal["monthly", "biweekly"]
Execution = Literal["auto", "minute", "daily_proxy"]
DEFAULT_ETFS = ("QQQ", "SPY", "SMH", "XLE", "XLV", "EEM", "GLD", "TLT")
DEFAULT_PRODUCTS = ("CU", "AL", "AU", "AG", "RB", "LH", "LC", "IF")
DEFAULT_US_START = date(2020, 1, 2)
DEFAULT_IS_END = date(2024, 6, 28)


def iso_date(value):
    if type(value) is date:
        day = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        day = date.fromisoformat(value)
    else:
        raise ValueError("expected YYYY-MM-DD")
    if not 1990 <= day.year <= 2100:
        raise ValueError("date outside supported range")
    return day


def boolean(value):
    if type(value) is not bool:
        raise ValueError("expected boolean")
    return value


IsoDate = Annotated[date, BeforeValidator(iso_date)]
AllowHttp = Annotated[Literal[True], BeforeValidator(boolean)]
DisallowHttp = Annotated[Literal[False], BeforeValidator(boolean)]
Tax = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Symbol = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z0-9.-]{1,10}$")]
Product = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{1,3}$")]


class DataCenterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DataCenterAshareRequest(DataCenterInput):
    task_type: Literal["ashare_sync"]
    max_sessions: int = Field(15, strict=True, ge=1, le=60)
    skip_phase19: StrictBool = False
    allow_market_http: AllowHttp


class DataCenterUsSyncRequest(DataCenterInput):
    task_type: Literal["lake_us_sync"]
    provider: Literal["alpaca", "massive"] = "alpaca"
    symbols: list[Symbol] = Field(default_factory=lambda: list(DEFAULT_ETFS), min_length=1, max_length=30)
    start_date: IsoDate = DEFAULT_US_START
    end_date: IsoDate | None = None
    timeframe: Literal["1m", "1d", "both"] = "1m"
    probe_days: int = Field(60, strict=True, ge=0, le=90)
    run_study: StrictBool = True
    is_end: IsoDate = DEFAULT_IS_END
    frequency: Frequency = "monthly"
    dividend_tax: Tax = 0.30
    allow_market_http: AllowHttp

    @model_validator(mode="after")
    def check_range(self):
        if len(set(self.symbols)) != len(self.symbols) or any(not any(c.isalnum() for c in s) for s in self.symbols):
            raise ValueError("symbols must be unique and contain a letter or digit")
        if self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        if self.run_study and (not set(DEFAULT_ETFS).issubset(self.symbols)
                               or not self.start_date < self.is_end
                               or self.end_date and not self.is_end < self.end_date):
            raise ValueError("study requires all eight ETFs and start_date < is_end < end_date")
        return self


class DataCenterUsStudyRequest(DataCenterInput):
    task_type: Literal["lake_us_study"]
    start_date: IsoDate = DEFAULT_US_START
    is_end: IsoDate = DEFAULT_IS_END
    end_date: IsoDate | None = None
    execution: Execution = "auto"
    frequency: Frequency = "monthly"
    dividend_tax: Tax = 0.30
    allow_market_http: DisallowHttp = False

    @model_validator(mode="after")
    def check_range(self):
        if not self.start_date < self.is_end or self.end_date and not self.is_end < self.end_date:
            raise ValueError("study requires start_date < is_end < end_date")
        return self


class DataCenterFuturesRequest(DataCenterInput):
    task_type: Literal["lake_futures_sync"]
    products: list[Product] = Field(default_factory=lambda: list(DEFAULT_PRODUCTS), min_length=1, max_length=8)
    start_date: IsoDate = date(2019, 12, 25)
    end_date: IsoDate | None = None
    allow_market_http: AllowHttp

    @model_validator(mode="after")
    def check_range(self):
        if len(set(self.products)) != len(self.products) or not set(self.products).issubset(DEFAULT_PRODUCTS):
            raise ValueError("unsupported or duplicate futures product")
        if self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        return self


DataCenterRequest = Annotated[
    DataCenterAshareRequest | DataCenterUsSyncRequest | DataCenterUsStudyRequest | DataCenterFuturesRequest,
    Field(discriminator="task_type"),
]


class DataCenterRun(BaseModel):
    id: UUID
    request: DataCenterRequest
    task_type: DataTaskType
    state: RunState
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    pid: int | None = None
    stage: str
    message: str
    progress_pct: float = 0
    completed_units: int = 0
    total_units: int = 0
    current_item: str | None = None
    elapsed_seconds: float = 0
    exit_code: int | None = None
    result_summary: dict[str, int | float | str | None] | None = None
    market_http_requests: Literal[0] = 0


class DataCenterLogs(BaseModel):
    id: UUID
    text: str
    truncated: bool
    market_http_requests: Literal[0] = 0


class DataCenterCredentials(BaseModel):
    tushare_ready: bool
    alpaca_ready: bool
    massive_rest_ready: bool
    massive_s3_ready: bool


class DataCenterEnvironment(BaseModel):
    api_read_only: bool
    auto_refresh_enabled: bool
    lake_deps_ready: bool
    credentials: DataCenterCredentials
    lake_dir: str
    runtime_dir: str


class DataCenterOrder(BaseModel):
    code: str | None = None
    opening_day: date | None = None
    shares: int | None = None
    side: str | None = None
    state: str | None = None


class DataCenterAllocation(BaseModel):
    name: str
    weight_pct: float


class DataCenterHardData(BaseModel):
    feed_key: str
    label: str
    latest_date: date | None = None
    latest_value: float | None = None
    unit: str | None = None
    trend_tag: str | None = None
    chg_1d_pct: float | None = None
    chg_5d_pct: float | None = None
    chg_20d_pct: float | None = None


class DataCenterBrief(BaseModel):
    e4m_ticket_count: int = 0
    e4m_orders_preview: list[DataCenterOrder] = Field(default_factory=list)
    macro_allocations: list[DataCenterAllocation] = Field(default_factory=list)
    extremes_summary: dict[str, int] = Field(default_factory=dict)
    hard_data_items: list[DataCenterHardData] = Field(default_factory=list)


class DataCenterAshareStatus(BaseModel):
    latest_session: date | None = None
    sidecar_state: str
    sidecar_as_of: date | None = None
    auto_refresh_last_checked: str | None = None
    auto_refresh_state: str | None = None
    phase19_last_status: dict | None = None
    brief_summary: DataCenterBrief


class DataCenterLakeWatermark(BaseModel):
    dataset: str
    last_date: date | None
    updated_at: datetime
    status: str | None = None
    rows: int | None = None
    requested_through: date | None = None


class DataCenterFuturesSnapshot(BaseModel):
    underlying: str
    trade_date: date
    dominant_contract: str
    cont_close: float | None
    momentum_20d_pct: float | None
    momentum_60d_pct: float | None
    total_vol: float | None
    unit: str | None
    destock_5d_pct: float | None
    destock_20d_pct: float | None


class DataCenterStudyMetric(BaseModel):
    model: str
    window: Literal["IS", "OOS"]
    first: date
    last: date
    sessions: int
    cagr: float | None = None
    max_drawdown: float | None = None
    sharpe: float | None = None
    calmar: float | None = None


class DataCenterStudyComparison(BaseModel):
    baseline: str
    observed_calmar_lift: float | None = None
    p_upper: float | None = None


class DataCenterEquityPoint(BaseModel):
    date: date
    binance_dual_momentum: float
    zero_cost_dual_momentum: float
    spy_buy_hold: float
    eight_etf_equal_weight: float


class DataCenterStudy(BaseModel):
    status: Literal["not_run", "ready"] = "not_run"
    verdict: str | None = None
    execution_granularity: Literal["minute", "daily_proxy"] | None = None
    observations: int | None = None
    metrics: list[DataCenterStudyMetric] = Field(default_factory=list)
    comparisons: list[DataCenterStudyComparison] = Field(default_factory=list)
    equity: list[DataCenterEquityPoint] = Field(default_factory=list)
    report_summary: str | None = None


class DataCenterLocks(BaseModel):
    ashare_busy: bool
    lake_busy: bool


class DataCenterOverview(BaseModel):
    environment: DataCenterEnvironment
    ashare_status: DataCenterAshareStatus
    lake_status: Literal["ready", "uninitialized", "deps_missing", "busy", "degraded"]
    lake_coverage: dict[Literal["catalog", "sync_watermarks", "v_cn_futures_inventory_signals"],
                        Literal["ok", "failed", "not_read"]] | None = None
    lake_last_success_at: datetime | None = None
    lake_diagnostic: str | None = None
    lake_watermarks: list[DataCenterLakeWatermark]
    us_etf_study: DataCenterStudy
    cn_futures_snapshot: list[DataCenterFuturesSnapshot]
    active_locks: DataCenterLocks
    market_http_requests: Literal[0] = 0
