"""Pure helpers for historical candle validation and metadata."""

from __future__ import annotations

import math
import time
from typing import Any, Mapping, Sequence

from ..mt5.timeframes import TIMEFRAME_SECONDS, normalize_timeframe
from ..reliability.common import iso_utc, parse_epoch
from ..services.data_validator import validate_ohlc

_NUMERIC_FIELDS = ("open", "high", "low", "close")


def validate_candle_records(
    candles: Sequence[Mapping[str, Any]] | None,
    timeframe: str,
    *,
    now_epoch: float | None = None,
    future_tolerance_seconds: float = 10.0,
) -> dict[str, Any]:
    """Validate records without altering OHLC values.

    Returns ``valid`` records sorted by epoch plus structured rejection reasons.
    Invalid records are flagged and counted; the remaining batch is preserved.
    """
    tf = normalize_timeframe(timeframe)
    duration = int(TIMEFRAME_SECONDS[tf])
    now = float(now_epoch if now_epoch is not None else time.time())
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for index, item in enumerate(candles or []):
        reasons: list[str] = []
        try:
            epoch = int(parse_epoch(item.get("epoch") if item.get("epoch") is not None else item.get("time")))
        except Exception:
            reasons.append("invalid_timestamp")
            epoch = 0
        if epoch <= 0:
            reasons.append("invalid_timestamp")
        values: dict[str, float] = {}
        for field in _NUMERIC_FIELDS:
            try:
                value = float(item.get(field))
            except (TypeError, ValueError):
                reasons.append(f"invalid_{field}")
                value = 0.0
            if not math.isfinite(value) or value <= 0:
                if f"invalid_{field}" not in reasons:
                    reasons.append(f"invalid_{field}")
            values[field] = value
        if not reasons and not validate_ohlc(
            values["open"], values["high"], values["low"], values["close"]
        ):
            reasons.append("invalid_ohlc_relationship")
        # Broker timestamp offsets are not evidence of invalid data; only
        # reject timestamps that are clearly in the future.
        if epoch > 0 and epoch > now + float(future_tolerance_seconds):
            reasons.append("future_candle")
        record = dict(item)
        record["epoch"] = epoch
        record["timeframe"] = tf
        if reasons:
            rejected.append({"index": index, "epoch": epoch or None, "reasons": reasons})
            continue
        valid.append(record)

    original_order = [int(parse_epoch(item.get("epoch")) or 0) for item in valid]
    valid = deduplicate_candles(valid)
    normalized_order = [int(parse_epoch(item.get("epoch")) or 0) for item in valid]
    return {
        "valid": valid,
        "valid_count": len(valid),
        "invalid_count": len(rejected),
        "duplicate_count": len(original_order) - len(normalized_order),
        "reordered": original_order != normalized_order,
        "rejected": rejected,
        "timeframe": tf,
        "interval_seconds": duration,
    }


def deduplicate_candles(candles: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate by epoch, keeping the last observation, then sort."""
    by_epoch: dict[int, dict[str, Any]] = {}
    for item in candles:
        try:
            epoch = int(parse_epoch(item.get("epoch")))
        except Exception:
            continue
        by_epoch[epoch] = dict(item)
        by_epoch[epoch]["epoch"] = epoch
    return [by_epoch[key] for key in sorted(by_epoch)]


def expected_interval_count(
    start_epoch: int, end_epoch: int, timeframe: str
) -> int:
    """Count expected timeframe boundaries in an inclusive UTC range."""
    tf = normalize_timeframe(timeframe)
    duration = int(TIMEFRAME_SECONDS[tf])
    if duration <= 0 or end_epoch < start_epoch:
        return 0
    return int((end_epoch - start_epoch) // duration) + 1


def iso_range(start_epoch: int | None, end_epoch: int | None) -> dict[str, str | None]:
    return {
        "start": iso_utc(start_epoch) if start_epoch is not None else None,
        "end": iso_utc(end_epoch) if end_epoch is not None else None,
    }


def coverage_status(
    *, cached_count: int, expected_count: int, suspicious_gaps: int, has_data: bool
) -> str:
    if not has_data or cached_count <= 0:
        return "EMPTY"
    if suspicious_gaps > 0:
        return "GAPS_DETECTED"
    if expected_count > 0 and cached_count >= expected_count:
        return "COMPLETE"
    return "PARTIAL"


__all__ = [
    "coverage_status",
    "deduplicate_candles",
    "expected_interval_count",
    "iso_range",
    "validate_candle_records",
]
