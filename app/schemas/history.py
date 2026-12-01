"""Request contracts for Phase 21 historical cache endpoints."""

from __future__ import annotations

from pydantic import BaseModel, Field


class RepairRequest(BaseModel):
    """Bounded authenticated repair request."""

    symbol: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._#-]+$")
    timeframe: str = Field(default="M5", min_length=1, max_length=8)
    start: str = Field(min_length=1, max_length=64)
    end: str = Field(min_length=1, max_length=64)


__all__ = ["RepairRequest"]
