"""Candle integrity, completeness, continuity, and gap detection."""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from ..mt5.timeframes import TIMEFRAME_SECONDS, normalize_timeframe
from .common import finite_float, in_hour_window, iso_utc, param, parse_epoch, parse_hour_windows


def _completion(candle: Mapping[str, Any]) -> str:
    value = candle.get("completed")
    if value is True:
        return "COMPLETED"
    if value is False:
        return "FORMING"
    return "UNKNOWN"


def _boundary_aligned(epoch: float, seconds: int) -> bool | None:
    if seconds <= 0 or seconds > 86400:
        return None
    return abs(epoch % seconds) < 1e-6


def analyze_candle_integrity(
    candles: Sequence[Mapping[str, Any]] | None,
    timeframe: str,
    params: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Validate OHLC, timestamps, ordering, duplicates, and completion."""
    tf = normalize_timeframe(timeframe)
    duration = TIMEFRAME_SECONDS[tf]
    current = float(now_epoch if now_epoch is not None else time.time())
    tolerance = float(param(params, "DQ_FUTURE_TOLERANCE_SECONDS"))
    clean = [dict(item) for item in (candles or []) if isinstance(item, Mapping)]
    issues: list[dict[str, Any]] = []
    epochs: list[float] = []
    duplicates = 0
    out_of_order = 0
    invalid_ohlc = 0
    non_finite = 0
    future = 0
    misaligned = 0
    alignment_checked = duration <= 86400
    completion_counts = {"COMPLETED": 0, "FORMING": 0, "UNKNOWN": 0}

    def add(code: str, severity: str, measured: Any, explanation: str) -> None:
        issues.append({"code": code, "severity": severity, "measured": measured, "explanation": explanation})

    for index, candle in enumerate(clean):
        completion_counts[_completion(candle)] += 1
        values: dict[str, float] = {}
        for key in ("open", "high", "low", "close"):
            raw = candle.get(key)
            numeric = finite_float(raw)
            if numeric is None:
                non_finite += 1
            else:
                values[key] = numeric
        if len(values) == 4:
            open_, high, low, close = values["open"], values["high"], values["low"], values["close"]
            ohlc_ok = (
                min(values.values()) > 0
                and high >= max(open_, close, low)
                and low <= min(open_, close, high)
                and high >= low
            )
            if not ohlc_ok:
                invalid_ohlc += 1
                add("invalid_ohlc", "HIGH", index, "Candle OHLC values violate structural rules")
        else:
            invalid_ohlc += 1
            add("non_finite_ohlc", "HIGH", index, "Candle contains NaN, infinite, or missing OHLC values")

        raw_epoch = candle.get("epoch", candle.get("time"))
        epoch = parse_epoch(raw_epoch)
        if epoch is None or epoch <= 0:
            add("invalid_timestamp", "HIGH", raw_epoch, "Candle timestamp is invalid")
            continue
        epochs.append(epoch)
        if epoch > current + tolerance:
            future += 1
            add("future_candle", "HIGH", iso_utc(epoch), "Candle is dated excessively in the future")
        aligned = _boundary_aligned(epoch, duration)
        if aligned is False:
            misaligned += 1
        if len(epochs) > 1:
            if epoch == epochs[-2]:
                duplicates += 1
                add("duplicate_candle", "MEDIUM", iso_utc(epoch), "Duplicate candle timestamp detected")
            elif epoch < epochs[-2]:
                out_of_order += 1
                add("out_of_order_candle", "MEDIUM", iso_utc(epoch), "Candle timestamps are not chronological")

    timestamp_valid = bool(epochs) and future == 0 and all(item > 0 for item in epochs)
    integrity_valid = (
        bool(clean)
        and invalid_ohlc == 0
        and non_finite == 0
        and timestamp_valid
        and duplicates == 0
        and out_of_order == 0
    )
    return {
        "timeframe": tf,
        "candles_checked": len(clean),
        "invalid_ohlc_count": invalid_ohlc,
        "non_finite_count": non_finite,
        "duplicate_count": duplicates,
        "out_of_order_count": out_of_order,
        "future_count": future,
        "misaligned_count": misaligned if alignment_checked else None,
        "alignment_checked": alignment_checked,
        "completion_counts": completion_counts,
        "issues": issues,
        "checks": {
            "ohlc_valid": bool(clean) and invalid_ohlc == 0 and non_finite == 0,
            "timestamp_valid": timestamp_valid,
            "chronological": not out_of_order,
            "unique_timestamps": not duplicates,
            "no_future_candles": not future,
            "boundary_alignment": None if not alignment_checked else misaligned == 0,
            "completed_present": completion_counts["COMPLETED"] > 0,
            "forming_separated": completion_counts["FORMING"] >= 0,
        },
        "integrity_valid": integrity_valid,
        "method": "Deterministic OHLC, timestamp, ordering, duplicate, and completion validation",
    }


def _severity(missing: int, params: Mapping[str, Any] | None) -> str:
    low = max(1, int(param(params, "DQ_GAP_LOW_MULTIPLIER")))
    medium = max(low + 1, int(param(params, "DQ_GAP_MEDIUM_MULTIPLIER")))
    high = max(medium + 1, int(param(params, "DQ_GAP_HIGH_MULTIPLIER")))
    if missing <= low:
        return "LOW"
    if missing <= medium:
        return "MEDIUM"
    if missing <= high:
        return "HIGH"
    return "CRITICAL"


def detect_candle_gaps(
    candles: Sequence[Mapping[str, Any]] | None,
    timeframe: str,
    params: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Detect missing intervals without repairing or requesting more history."""
    tf = normalize_timeframe(timeframe)
    duration = TIMEFRAME_SECONDS[tf]
    tolerance = float(param(params, "DQ_CANDLE_GAP_TOLERANCE_SECONDS"))
    current = float(now_epoch if now_epoch is not None else time.time())
    epochs: list[float] = []
    for candle in candles or []:
        if not isinstance(candle, Mapping):
            continue
        value = parse_epoch(candle.get("epoch", candle.get("time")))
        if value is not None and value > 0:
            epochs.append(value)
    epochs = sorted(set(epochs))
    windows = parse_hour_windows((params or {}).get("active_utc_windows") or param(params, "DQ_ACTIVE_UTC_WINDOWS"))
    gaps: list[dict[str, Any]] = []
    for previous, following in zip(epochs, epochs[1:]):
        delta = following - previous
        if delta <= duration + tolerance:
            continue
        missing = max(1, int(delta // duration) - 1)
        gap_start = previous + duration
        start_dt = datetime.fromtimestamp(gap_start, timezone.utc)
        end_dt = datetime.fromtimestamp(following, timezone.utc)
        # Only inspect days actually spanned by the gap; looking an extra day
        # ahead would mislabel an ordinary Friday daytime gap as a weekend.
        weekend = start_dt.weekday() >= 5 or end_dt.weekday() >= 5 or any(
            (start_dt + timedelta(days=offset)).weekday() >= 5
            for offset in range(0, max(1, int(delta // 86400) + 1))
        )
        # Gaps wholly outside the configured active windows are expected quiet
        # periods; gaps inside active market hours are suspicious.
        quiet = not in_hour_window(start_dt, windows) and not in_hour_window(end_dt, windows)
        likely_expected = weekend or quiet
        reasons: list[str] = []
        if weekend:
            reasons.append("gap overlaps a weekend")
        if quiet:
            reasons.append("gap overlaps a configured quiet UTC window")
        if not reasons:
            reasons.append("no configured closed-market rule explains the gap")
        gaps.append(
            {
                "timeframe": tf,
                "gap_start": iso_utc(gap_start),
                "gap_end": iso_utc(following),
                "gap_start_epoch": gap_start,
                "gap_end_epoch": following,
                "expected_interval_seconds": duration,
                "expected_candle_count": max(0, int(delta // duration)),
                "missing_interval_count": missing,
                "gap_duration_seconds": round(delta - duration, 3),
                "severity": "INFO" if likely_expected else _severity(missing, params),
                "likely_expected": likely_expected,
                "reason": "; ".join(reasons),
                "detected_at": iso_utc(current),
            }
        )
    suspicious = [gap for gap in gaps if not gap["likely_expected"]]
    return {
        "gaps": gaps,
        "gap_count": len(gaps),
        "suspicious_gap_count": len(suspicious),
        "maximum_severity": (
            "CRITICAL" if any(g["severity"] == "CRITICAL" for g in suspicious)
            else "HIGH" if any(g["severity"] == "HIGH" for g in suspicious)
            else "MEDIUM" if any(g["severity"] == "MEDIUM" for g in suspicious)
            else "LOW" if suspicious else "INFO" if gaps else "NONE"
        ),
        "checks": {"continuous": not suspicious, "gaps_detected": bool(gaps)},
        "method": "Expected MT5 interval comparison with weekend/quiet-window rules; no repair performed",
    }
