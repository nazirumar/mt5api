"""Phase 24 market intelligence event endpoints (read-only)."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..dependencies import AppContext, get_context, require_api_key
from . import ok

router = APIRouter(
    prefix="/market",
    tags=["market-intelligence"],
    dependencies=[Depends(require_api_key)],
)


def _ctx(request: Request) -> AppContext:
    return get_context(request)


@router.get("/events", summary="List market intelligence events")
async def list_market_events(
    request: Request,
    symbol: str | None = None,
    timeframe: str | None = None,
    event_type: str | None = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 100,
) -> dict[str, Any]:
    ctx = _ctx(request)
    rows = ctx.intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, event_type=event_type, limit=limit)
    return ok({"events": rows, "count": len(rows)})


@router.get("/events/{event_id}", summary="Get market intelligence event")
async def get_market_event(request: Request, event_id: str) -> dict[str, Any]:
    row = _ctx(request).intelligence_engine.repository.get_event(event_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Event not found"})
    return ok(row)


@router.get("/events/latest/{symbol}", summary="Latest events for symbol")
async def latest_market_events(
    request: Request,
    symbol: str,
    timeframe: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
) -> dict[str, Any]:
    rows = _ctx(request).intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, limit=limit)
    return ok({"symbol": symbol, "events": rows, "count": len(rows)})


@router.get("/structure/{symbol}", summary="Latest structure state/events for symbol")
async def market_structure(request: Request, symbol: str, timeframe: str | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    rows = _ctx(request).intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, limit=500)
    structure = [r for r in rows if str(r.get("event_type", "")).startswith("market.structure.")][:limit]
    return ok({"symbol": symbol, "timeframe": timeframe, "events": structure, "count": len(structure)})


@router.get("/fvg/{symbol}", summary="Latest FVG events for symbol")
async def market_fvg(request: Request, symbol: str, timeframe: str | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    rows = _ctx(request).intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, limit=500)
    fvg = [r for r in rows if str(r.get("event_type", "")).startswith("market.fvg.")][:limit]
    return ok({"symbol": symbol, "timeframe": timeframe, "events": fvg, "count": len(fvg)})


@router.get("/liquidity/{symbol}", summary="Latest liquidity events for symbol")
async def market_liquidity(request: Request, symbol: str, timeframe: str | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    rows = _ctx(request).intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, limit=500)
    liq = [r for r in rows if str(r.get("event_type", "")).startswith("market.liquidity.")][:limit]
    return ok({"symbol": symbol, "timeframe": timeframe, "events": liq, "count": len(liq)})


@router.get("/regime/{symbol}", summary="Latest regime events for symbol")
async def market_regime(request: Request, symbol: str, timeframe: str | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    rows = _ctx(request).intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, limit=500)
    regime = [r for r in rows if str(r.get("event_type", "")).startswith("market.regime.")][:limit]
    return ok({"symbol": symbol, "timeframe": timeframe, "events": regime, "count": len(regime)})


@router.get("/displacement/{symbol}", summary="Latest displacement events for symbol")
async def market_displacement(request: Request, symbol: str, timeframe: str | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    rows = _ctx(request).intelligence_engine.repository.list_events(symbol=symbol, timeframe=timeframe, limit=500)
    disp = [r for r in rows if str(r.get("event_type", "")).startswith("market.displacement.")][:limit]
    return ok({"symbol": symbol, "timeframe": timeframe, "events": disp, "count": len(disp)})
