"""Phase 23 market alert CRUD, lifecycle, events, and health endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..core.exceptions import InvalidRequestError, RateLimitError, SymbolNotFoundError
from ..core.security import client_identifier
from ..dependencies import AppContext, get_context, require_api_key
from ..mt5.timeframes import normalize_timeframe
from ..schemas.alerts import AlertCreate, AlertUpdate
from . import ok

router = APIRouter(
    prefix="/alerts",
    tags=["alerts"],
    dependencies=[Depends(require_api_key)],
)


def _ctx(request: Request) -> AppContext:
    return get_context(request)


def _validate_symbol(ctx: AppContext, symbol: str) -> str:
    try:
        info = ctx.symbols.get_symbol(symbol)
        return str(info.get("symbol") or symbol)
    except SymbolNotFoundError:
        raise
    except Exception as exc:
        raise InvalidRequestError(f"Unable to validate symbol: {type(exc).__name__}") from exc


def _validate_payload(ctx: AppContext, payload: AlertCreate | AlertUpdate, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    data = payload.model_dump(exclude_unset=True)
    base = dict(existing or {})
    merged = {**base, **data}
    if "condition" in data and isinstance(data["condition"], dict):
        merged["condition"] = data["condition"]
    if "symbol" in merged and merged["symbol"]:
        merged["symbol"] = _validate_symbol(ctx, str(merged["symbol"]))
    if merged.get("timeframe"):
        merged["timeframe"] = normalize_timeframe(str(merged["timeframe"]))
    # Re-validate merged payload through AlertCreate rules for strictness.
    validated = AlertCreate(**{k: merged[k] for k in AlertCreate.model_fields if k in merged})
    out = validated.model_dump()
    out["expires_at"] = validated.expires_at
    if existing is not None:
        # keep only fields user supplied
        result = {}
        for key in data.keys():
            if key == "condition":
                result["condition_config"] = out["condition"]
            elif key == "expires_at":
                result["expires_at"] = out["expires_at"]
            elif key == "timeframe":
                result["timeframe"] = out["timeframe"]
            elif key == "symbol":
                result["symbol"] = out["symbol"]
            else:
                result[key] = out[key]
        if "enabled" in result and "status" not in result:
            result["status"] = "ACTIVE" if result["enabled"] else "PAUSED"
        return result
    out["condition_config"] = out.pop("condition")
    out["status"] = "ACTIVE" if out.get("enabled", True) else "PAUSED"
    return out


@router.get("", summary="List alerts")
async def list_alerts(
    request: Request,
    symbol: str | None = None,
    status: str | None = None,
    enabled: bool | None = None,
    alert_type: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    ctx = _ctx(request)
    if symbol:
        symbol = _validate_symbol(ctx, symbol)
    rows = await asyncio.to_thread(
        ctx.alert_engine.repository.list_alerts,
        symbol=symbol,
        status=status,
        enabled=enabled,
        alert_type=alert_type,
        limit=limit,
        offset=offset,
    )
    return ok({"alerts": rows, "count": len(rows)})


@router.post("", summary="Create alert")
async def create_alert(request: Request, payload: AlertCreate) -> dict[str, Any]:
    ctx = _ctx(request)
    if not ctx.settings.ALERTS_ENABLED:
        raise InvalidRequestError("Alerts are disabled", code="ALERTS_DISABLED")
    data = _validate_payload(ctx, payload)
    active_count = await asyncio.to_thread(ctx.alert_engine.repository.count_alerts, active_only=True)
    if active_count >= int(ctx.settings.ALERTS_MAX_ACTIVE):
        raise RateLimitError("Maximum active alert limit reached")
    symbol_count = await asyncio.to_thread(ctx.alert_engine.repository.count_alerts, symbol=data["symbol"], active_only=True)
    if symbol_count >= int(ctx.settings.ALERTS_MAX_PER_SYMBOL):
        raise RateLimitError("Maximum alerts per symbol reached")
    data["client_id"] = client_identifier(request, ctx.settings)
    row = await asyncio.to_thread(ctx.alert_engine.repository.create_alert, data)
    await ctx.alert_engine.reload()
    return ok(row)


@router.get("/events", summary="List alert events")
async def list_alert_events(
    request: Request,
    alert_id: str | None = None,
    symbol: str | None = None,
    event_type: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    ctx = _ctx(request)
    if symbol:
        symbol = _validate_symbol(ctx, symbol)
    rows = await asyncio.to_thread(
        ctx.alert_engine.repository.list_events,
        alert_id=alert_id,
        symbol=symbol,
        event_type=event_type,
        limit=limit,
        offset=offset,
    )
    return ok({"events": rows, "count": len(rows)})


@router.get("/events/{event_id}", summary="Get alert event")
async def get_alert_event(request: Request, event_id: str) -> dict[str, Any]:
    ctx = _ctx(request)
    row = await asyncio.to_thread(ctx.alert_engine.repository.get_event, event_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Alert event not found"})
    return ok(row)


@router.get("/health", summary="Alert engine health")
async def alerts_health(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    return ok(ctx.alert_engine.health())


@router.get("/{alert_id}", summary="Get alert")
async def get_alert(request: Request, alert_id: str) -> dict[str, Any]:
    ctx = _ctx(request)
    row = await asyncio.to_thread(ctx.alert_engine.repository.get_alert, alert_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Alert not found"})
    return ok(row)


@router.patch("/{alert_id}", summary="Update alert")
async def update_alert(request: Request, alert_id: str, payload: AlertUpdate) -> dict[str, Any]:
    ctx = _ctx(request)
    existing = await asyncio.to_thread(ctx.alert_engine.repository.get_alert, alert_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Alert not found"})
    updates = _validate_payload(ctx, payload, existing=existing)
    row = await asyncio.to_thread(ctx.alert_engine.repository.update_alert, alert_id, updates)
    await ctx.alert_engine.reload()
    return ok(row)


@router.delete("/{alert_id}", summary="Delete alert")
async def delete_alert(request: Request, alert_id: str) -> dict[str, Any]:
    ctx = _ctx(request)
    deleted = await asyncio.to_thread(ctx.alert_engine.repository.delete_alert, alert_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Alert not found"})
    await ctx.alert_engine.reload()
    return ok({"deleted": True, "id": alert_id})


@router.post("/{alert_id}/enable", summary="Enable alert")
async def enable_alert(request: Request, alert_id: str) -> dict[str, Any]:
    ctx = _ctx(request)
    row = await asyncio.to_thread(ctx.alert_engine.repository.update_alert, alert_id, {"enabled": True, "status": "ACTIVE"})
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Alert not found"})
    await ctx.alert_engine.reload()
    return ok(row)


@router.post("/{alert_id}/disable", summary="Disable alert")
async def disable_alert(request: Request, alert_id: str) -> dict[str, Any]:
    ctx = _ctx(request)
    row = await asyncio.to_thread(ctx.alert_engine.repository.update_alert, alert_id, {"enabled": False, "status": "PAUSED"})
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "NOT_FOUND", "message": "Alert not found"})
    await ctx.alert_engine.reload()
    return ok(row)
