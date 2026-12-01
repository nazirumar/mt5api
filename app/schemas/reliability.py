"""Response models for Phase 20 feed reliability endpoints."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class FeedHealthResponse(BaseModel):
    generated_at: str | None = None
    status: str
    lifecycle_state: str
    mt5: dict[str, Any]
    collector: dict[str, Any]
    feed_activity: dict[str, Any]
    recovery: dict[str, Any]
    open_issues: list[dict[str, Any]] = Field(default_factory=list)
    quality: dict[str, Any]
    broker_clock: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    disclaimer: str | None = None


class SymbolQualityResponse(BaseModel):
    generated_at: str | None = None
    symbol: str
    timeframe: str
    lookback: int
    quote: dict[str, Any]
    freshness: dict[str, Any]
    validation: dict[str, Any]
    candle_integrity: dict[str, Any]
    candle_gaps: dict[str, Any]
    spread: dict[str, Any]
    tracker: dict[str, Any] = Field(default_factory=dict)
    quality: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)
    missing_data: list[str] = Field(default_factory=list)
    disclaimer: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class ReliabilityEventRecord(BaseModel):
    timestamp: str | None = None
    level: str | None = None
    event_id: str | None = None
    event_type: str | None = None
    severity: str | None = None
    symbol: str | None = None
    timeframe: str | None = None
    status: str | None = None
    reason: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    recovery: dict[str, Any] | None = None
    request_id: str | None = None
