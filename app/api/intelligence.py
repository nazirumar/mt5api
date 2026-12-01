"""Phase 24 intelligence REST endpoints (read-only, deterministic)."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..dependencies import AppContext, get_context, require_api_key
from . import ok

router = APIRouter(
    prefix="/intelligence",
    tags=["intelligence"],
    dependencies=[Depends(require_api_key)],
)


def _ctx(request: Request) -> AppContext:
    return get_context(request)


@router.get("/health", summary="Intelligence engine health")
async def intelligence_health(request: Request) -> dict[str, Any]:
    return ok(_ctx(request).intelligence_engine.health())


@router.get("/config", summary="Intelligence engine config")
async def intelligence_config(request: Request) -> dict[str, Any]:
    return ok(_ctx(request).intelligence_engine.config())


@router.get("/stats", summary="Intelligence engine stats")
async def intelligence_stats(request: Request) -> dict[str, Any]:
    return ok(_ctx(request).intelligence_engine.stats())
