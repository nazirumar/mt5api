"""Phase 20 authenticated feed reliability endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from ..core.context import get_request_id
from ..core.exceptions import InvalidRequestError
from ..dependencies import AppContext, get_context, require_api_key
from ..schemas.common import APIResponse
from ..schemas.reliability import (
    FeedHealthResponse,
    ReliabilityEventRecord,
    SymbolQualityResponse,
)
from . import ok

router = APIRouter(
    prefix="/market",
    tags=["market"],
    dependencies=[Depends(require_api_key)],
)

_SEVERITIES = {"INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"}
_EVENT_STATUSES = {"OPEN", "RECOVERED"}


@router.get(
    "/feed-health",
    summary="Global feed health",
    description=(
        "Deterministic, read-only reliability classification derived from the "
        "shared collector and existing services. No new MT5 polling is performed."
    ),
    response_model=APIResponse[FeedHealthResponse],
)
async def feed_health(request: Request) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    payload = await asyncio.to_thread(ctx.reliability_engine.feed_health)
    return ok(payload)


@router.get(
    "/quality/{symbol}",
    summary="Per-symbol feed quality",
    description=(
        "Bounded quote, candle, spread, freshness, and anomaly checks for one "
        "broker-native symbol. Uses one history slot and no new MT5 connector. "
        "The score measures data reliability only, not trade confidence."
    ),
    response_model=APIResponse[SymbolQualityResponse],
)
async def symbol_quality(
    request: Request,
    symbol: str,
    timeframe: Annotated[str | None, Query(max_length=16)] = None,
    lookback: Annotated[int | None, Query(ge=1, le=2000)] = None,
    include_candle_checks: Annotated[bool, Query()] = True,
    include_quote_checks: Annotated[bool, Query()] = True,
    include_spread_checks: Annotated[bool, Query()] = True,
) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    maximum = int(ctx.settings.DQ_MAX_LOOKBACK)
    if lookback is not None and lookback > maximum:
        raise InvalidRequestError(
            f"lookback must be <= {maximum}", details={"max_lookback": maximum}
        )
    slot = await ctx.history_limiter.acquire(request)
    async with slot:
        payload = await asyncio.to_thread(
            ctx.reliability_engine.symbol_quality,
            symbol,
            timeframe,
            lookback,
            include_quote_checks=include_quote_checks,
            include_candle_checks=include_candle_checks,
            include_spread_checks=include_spread_checks,
        )
    return ok(payload)


@router.get(
    "/reliability/events",
    summary="Reliability events",
    description=(
        "Authenticated reliability transitions from existing SQLite ServiceEvent "
        "rows. Structured filters operate on sanitized event details."
    ),
    response_model=APIResponse[list[ReliabilityEventRecord]],
)
async def reliability_events(
    request: Request,
    limit: Annotated[int | None, Query(ge=1, le=2000)] = None,
    symbol: Annotated[str | None, Query(max_length=64)] = None,
    severity: Annotated[str | None, Query(max_length=16)] = None,
    event_type: Annotated[str | None, Query(max_length=64)] = None,
    status: Annotated[str | None, Query(max_length=16)] = None,
    start: Annotated[str | None, Query(max_length=40, description="ISO UTC start")] = None,
    end: Annotated[str | None, Query(max_length=40, description="ISO UTC end")] = None,
) -> dict[str, Any]:
    ctx: AppContext = get_context(request)
    if severity is not None and severity.strip().upper() not in _SEVERITIES:
        raise InvalidRequestError("Invalid severity filter", details={"allowed": sorted(_SEVERITIES)})
    if status is not None and status.strip().upper() not in _EVENT_STATUSES:
        raise InvalidRequestError("Invalid status filter", details={"allowed": sorted(_EVENT_STATUSES)})
    records = await asyncio.to_thread(
        ctx.reliability_engine.reliability_events,
        limit,
        symbol=symbol,
        severity=severity,
        event_type=event_type,
        status=status,
        start=start,
        end=end,
    )
    return ok(records, count=len(records), request_id=get_request_id())
