"""Phase 23 notification status, history, and test endpoints."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from ..dependencies import AppContext, get_context, require_api_key
from . import ok

router = APIRouter(
    prefix="/notifications",
    tags=["notifications"],
    dependencies=[Depends(require_api_key)],
)


def _ctx(request: Request) -> AppContext:
    return get_context(request)


@router.get("/status", summary="Notification status")
async def notification_status(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    health = ctx.alert_engine.health()
    return ok(
        {
            "telegram": health.get("telegram", {}),
            "dispatcher": (health.get("notifications") or {}).get("dispatcher", {}),
            "counts": {
                "deliveries": (health.get("notifications") or {}).get("deliveries", 0),
                "failed": (health.get("notifications") or {}).get("failed", 0),
            },
        }
    )


@router.get("/history", summary="Notification delivery history")
async def notification_history(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    channel: str | None = None,
) -> dict[str, Any]:
    ctx = _ctx(request)
    rows = await asyncio.to_thread(ctx.alert_engine.repository.list_deliveries, limit=limit, offset=offset, channel=channel)
    return ok({"deliveries": rows, "count": len(rows)})


@router.post("/test", summary="Send a test Telegram notification")
async def notification_test(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    text = "Nazbeen MT5 Market Data API\nTest notification\nSource: Nazbeen MT5 Market Data API"
    result = await ctx.alert_engine.telegram.send_message(text)
    return ok(
        {
            "sent": bool(result.get("ok")),
            "status": result.get("status"),
            "target": result.get("target"),
            "error": result.get("error"),
            "telegram": ctx.alert_engine.telegram.status(),
        }
    )
