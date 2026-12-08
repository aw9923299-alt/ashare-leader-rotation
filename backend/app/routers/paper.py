"""Phase 26 paper trading API."""

import csv
import io
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response

from ..phase26_schemas import (
    PaperAnalytics, PaperCompare, PaperConflict, PaperCreate, PaperDeleted, PaperFills, PaperModels, PaperMutation,
    PaperPatch, PaperPortfolio, PaperPreview, PaperRebalanceRequest, PaperSync,
    Phase26BootstrapDefaultRequest, Phase26BootstrapDefaultResponse,
)
from ..schemas import Error
from ..services import paper_portfolio_service as service
from .ops import require_writable, validate_write_origin


router = APIRouter(prefix="/paper", tags=["Paper Trading"], responses={404: {"model": Error}, 409: {"model": Error}})


def paper_write(request: Request, x_shadow_ops: str | None = Header(None)):
    validate_write_origin(request, x_shadow_ops)


WRITE = dict(dependencies=[Depends(require_writable), Depends(paper_write)], responses={403: {"model": Error}})


@router.get("/models", response_model=PaperModels, operation_id="getPaperModels")
def models(request: Request):
    return service.models(request.app.state.settings)


@router.get("/portfolios", response_model=list[PaperPortfolio], operation_id="getPaperPortfolios")
def portfolios(request: Request, status: Literal["active", "archived", "all"] = "active"):
    return service.portfolios(request.app.state.settings, status)


@router.post("/portfolios", response_model=PaperMutation, status_code=201, operation_id="createPaperPortfolio", **WRITE)
def create(request: Request, payload: PaperCreate):
    return service.create(request.app.state.settings, payload)


@router.post("/portfolios/bootstrap-default", response_model=Phase26BootstrapDefaultResponse,
             operation_id="bootstrapDefaultPaperPortfolios", **WRITE)
def bootstrap_default(request: Request, payload: Phase26BootstrapDefaultRequest | None = None):
    return service.bootstrap_default(request.app.state.settings, payload or Phase26BootstrapDefaultRequest())


@router.patch("/portfolios/{portfolio_id}", response_model=PaperMutation, operation_id="patchPaperPortfolio", **WRITE)
def patch(request: Request, portfolio_id: str, payload: PaperPatch):
    return service.patch(request.app.state.settings, portfolio_id, payload)


@router.delete("/portfolios/{portfolio_id}", response_model=PaperDeleted, operation_id="deletePaperPortfolio", **WRITE)
def delete(request: Request, portfolio_id: str):
    return service.delete(request.app.state.settings, portfolio_id)


@router.post("/portfolios/{portfolio_id}/rebalance-preview", response_model=PaperPreview,
             operation_id="previewPaperRebalance", **WRITE)
def preview(request: Request, portfolio_id: str, payload: PaperRebalanceRequest | None = None):
    return service.rebalance(request.app.state.settings, portfolio_id, payload or PaperRebalanceRequest(), execute=False)


@router.post("/portfolios/{portfolio_id}/rebalance", response_model=PaperPreview,
             operation_id="executePaperRebalance", dependencies=WRITE["dependencies"],
             responses=WRITE["responses"] | {409: {"model": Error | PaperConflict}})
def rebalance(request: Request, portfolio_id: str, payload: PaperRebalanceRequest | None = None):
    return service.rebalance(request.app.state.settings, portfolio_id, payload or PaperRebalanceRequest(), execute=True)


@router.post("/sync", response_model=PaperSync, operation_id="syncPaperPortfolios", **WRITE)
def sync(request: Request):
    return service.sync(request.app.state.settings)


@router.get("/portfolios/{portfolio_id}/analytics", response_model=PaperAnalytics,
            operation_id="getPaperAnalytics")
def analytics(request: Request, portfolio_id: str):
    return service.analytics(request.app.state.settings, portfolio_id)


@router.get("/portfolios/{portfolio_id}/fills", response_model=PaperFills, operation_id="getPaperFills",
            responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}},
                             "headers": {"Content-Disposition": {"schema": {"type": "string"}}}}})
def fills(request: Request, portfolio_id: str, format: Literal["json", "csv"] = "json",
          offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500)):
    result = service.fills(request.app.state.settings, portfolio_id, offset=offset, limit=limit, export=format == "csv")
    if format == "json":
        return result
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=service.CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in result:
        label = row["name"]
        if label.lstrip().startswith(("=", "+", "-", "@")) or label.startswith(("\t", "\r", "\n")):
            row = row | {"name": "'" + label}
        writer.writerow(row)
    return Response(buffer.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="paper-fills-{portfolio_id}.csv"'})


@router.get("/compare", response_model=PaperCompare, operation_id="comparePaperPortfolios")
def compare(request: Request, ids: str = Query(max_length=600), align: Literal["common", "inception"] = "common"):
    keys = list(dict.fromkeys(token.strip() for token in ids.split(",") if token.strip()))
    if not 2 <= len(keys) <= 12:
        raise HTTPException(422, "请选择 2 至 12 个不同的模拟仓位")
    return service.compare(request.app.state.settings, keys, align)
