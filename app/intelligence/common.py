"""Shared helpers for Phase 24 intelligence: quality, envelopes, dedupe."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def quality_payload(*, detection_confidence: str = "MEDIUM", market_data_quality: str = "MEDIUM", reasons: list[str] | None = None) -> dict[str, Any]:
    return {
        "detection_confidence": detection_confidence,
        "market_data_quality": market_data_quality,
        "reasons": reasons or [],
    }


def event_envelope(*, event_type: str, symbol: str, timeframe: str | None, data: dict[str, Any], quality: dict[str, Any], rule_id: str | None = None) -> dict[str, Any]:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "symbol": symbol.upper(),
        "timeframe": timeframe,
        "timestamp": utc_now_iso(),
        "data": data,
        "quality": quality,
        "source": "Nazbeen MT5 Market Data API",
        "rule_id": rule_id,
    }


def dedupe_key(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:40]
