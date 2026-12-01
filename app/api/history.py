"""Phase 21 historical cache, gap, and repair endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from ..core.exceptions import InvalidRequestError
from ..core.security import client_identifier
from ..dependencies import AppContext, get_context, require_api_key
from ..mt5.timeframes import normalize_timeframe
from ..schemas.history import RepairRequest
from . import ok

router = APIRouter(
    prefix="/history",
    tags=["history"],
    dependencies=[Depends(require_api_key)],
)

_GAP_STATUSES = {
    "PENDING",
    "IN_PROGRESS",
    "REPAIRED",
    "PARTIALLY_REPAIRED",
    "UNRESOLVED",
    "FAILED",
    "SKIPPED",
}
_SEVERITIES = {"INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL", "UNKNOWN"}


def _valid_timeframe(value: str | None) -> str | None:
    if value is None:
        return None
    return normalize_timeframe(value)


@router.get(
    "/cache/coverage",
    summary="Historical cache coverage",
    description="Bounded per-series coverage metadata from persistent SQLite cache.",
)
async def cache_coverage(
    request: Request,
    symbol: Annotated[str | None, Query(max_length=64)] = None,
    timeframe: Annotated[str | None, Query(max_length=8)] = None,
) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    slot = await ctx.history_limiter.acquire(request)
    async with slot:
        rows = await asyncio.to_thread(
            ctx.history.coverage, symbol, _valid_timeframe(timeframe)
        )
    return ok(rows, count=len(rows))


@router.get(
    "/cache/stats",
    summary="Historical cache diagnostics",
    description="Bounded storage, hit-rate, fetch, and repair statistics. Cleanup is dry-run only.",
)
async def cache_stats(
    request: Request,
    dry_run: Annotated[bool, Query()] = True,
) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    slot = await ctx.history_limiter.acquire(request)
    async with slot:
        payload = await asyncio.to_thread(ctx.history.stats, dry_run=dry_run)
    return ok(payload)


@router.get(
    "/candles/{symbol}",
    summary="Cache-aware historical candles",
    description="Same candles as the compatibility endpoint plus Phase 21 cache metadata.",
)
async def historical_candles(
    request: Request,
    symbol: str,
    timeframe: Annotated[str, Query(description="M1...MN1")] = "M5",
    limit: Annotated[int | None, Query(ge=1)] = None,
    start: Annotated[str | None, Query(description="ISO-8601 UTC")] = None,
    end: Annotated[str | None, Query(description="ISO-8601 UTC")] = None,
) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    slot = await ctx.history_limiter.acquire(request)
    async with slot:
        payload = await asyncio.to_thread(
            ctx.history.retrieve, symbol, timeframe, limit, start, end
        )
    return ok(payload)


@router.get(
    "/gaps",
    summary="Historical gaps",
    description="Persisted suspicious and expected gaps with repair status.",
)
async def historical_gaps(
    request: Request,
    symbol: Annotated[str | None, Query(max_length=64)] = None,
    timeframe: Annotated[str | None, Query(max_length=8)] = None,
    status: Annotated[str | None, Query(max_length=24)] = None,
    severity: Annotated[str | None, Query(max_length=16)] = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 100,
) -> dict[str, Any]:
    if status is not None and status.strip().upper() not in _GAP_STATUSES:
        raise InvalidRequestError(
            "Invalid gap status filter", details={"allowed": sorted(_GAP_STATUSES)}
        )
    if severity is not None and severity.strip().upper() not in _SEVERITIES:
        raise InvalidRequestError(
            "Invalid severity filter", details={"allowed": sorted(_SEVERITIES)}
        )
    ctx: AppContext = get_context(request)
    rows = await asyncio.to_thread(
        ctx.history.gaps,
        symbol=symbol,
        timeframe=_valid_timeframe(timeframe),
        status=status,
        severity=severity,
        limit=limit,
    )
    return ok(rows, count=len(rows))


@router.post(
    "/repair",
    summary="Request bounded historical gap repair",
    description="Creates a bounded repair job without blocking on MT5 work.",
)
async def request_repair(request: Request, payload: RepairRequest) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    slot = await ctx.history_limiter.acquire(request)
    async with slot:
        result = await asyncio.to_thread(
            ctx.history.request_repair,
            payload.symbol,
            payload.timeframe,
            payload.start,
            payload.end,
            requested_by=client_identifier(request, ctx.settings)[:64],
        )
    return ok(result)


@router.get(
    "/repair/{job_id}",
    summary="Historical repair job status",
    description="Sanitized status for one bounded repair job.",
)
async def repair_status(request: Request, job_id: str) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    job = await asyncio.to_thread(ctx.history.job, job_id)
    if job is None:
        raise InvalidRequestError("Unknown repair job", details={"job_id": job_id})
    return ok(job)


__all__ = ["router"]
