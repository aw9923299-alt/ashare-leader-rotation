"""Additive Data Center contract for the expanded domestic futures universe."""

from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from research.cn_futures.products import ALL_PRODUCTS

from .phase23_schemas import AllowHttp, DataCenterInput, DataCenterRun, IsoDate, Product

PHASE24_FUTURES = "lake_futures_sync_phase24"


class Phase24FuturesRequest(DataCenterInput):
    task_type: Literal["lake_futures_sync_phase24"]
    products: list[Product] = Field(min_length=1, max_length=len(ALL_PRODUCTS))
    start_date: IsoDate = date(2019, 12, 25)
    end_date: IsoDate | None = None
    allow_market_http: AllowHttp

    @model_validator(mode="after")
    def check_request(self):
        if len(set(self.products)) != len(self.products) or not set(self.products).issubset(ALL_PRODUCTS):
            raise ValueError("unsupported or duplicate futures product")
        if self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        return self


class Phase24FuturesRun(DataCenterRun):
    task_type: Literal["lake_futures_sync_phase24"]
    request: Phase24FuturesRequest
