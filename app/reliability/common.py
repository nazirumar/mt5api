"""Shared deterministic helpers for Phase 20 reliability checks."""

from __future__ import annotations

import fnmatch
import math
from datetime import datetime, timezone
from typing import Any, Mapping

DEFAULT_DQ_PARAMS: dict[str, Any] = {
    "DQ_DEFAULT_TIMEFRAME": "M5",
    "DQ_MAX_LOOKBACK": 200,
    "DQ_FRESHNESS_PROFILES": "DEFAULT=30:90",
    "DQ_QUIET_FRESHNESS_MULTIPLIER": 3.0,
    "DQ_WEEKEND_FRESHNESS_MULTIPLIER": 8.0,
    "DQ_ACTIVE_UTC_WINDOWS": "7-16,12-21",
    "DQ_FUTURE_TOLERANCE_SECONDS": 10.0,
    "DQ_FROZEN_WINDOW_SECONDS": 300.0,
    "DQ_FROZEN_MIN_OBSERVATIONS": 4,
    "DQ_FROZEN_ALL_SYMBOLS_RATIO": 0.8,
    "DQ_CANDLE_GAP_TOLERANCE_SECONDS": 0.0,
    "DQ_GAP_LOW_MULTIPLIER": 1.0,
    "DQ_GAP_MEDIUM_MULTIPLIER": 2.0,
    "DQ_GAP_HIGH_MULTIPLIER": 5.0,
    "DQ_PRICE_JUMP_MIN_PCT": 0.5,
    "DQ_PRICE_JUMP_ATR_MULTIPLIER": 5.0,
    "DQ_SPREAD_WINDOW": 50,
    "DQ_MAX_OBSERVATIONS_PER_SYMBOL": 240,
    "DQ_MAX_TRACKED_SYMBOLS": 100,
    "DQ_EVENT_COOLDOWN_SECONDS": 300.0,
    "DQ_EVENT_RETENTION_HOURS": 168,
    "DQ_MAX_EVENT_QUERY_LIMIT": 200,
    "DQ_QUALITY_WEIGHTS": (
        "mt5_connected=15,quote_available=15,quote_fresh=15,quote_valid=10,"
        "candle_integrity=15,candle_continuity=10,timestamp_valid=10,"
        "spread_available=5,feed_activity=5"
    ),
    "CONTEXT_DATA_QUALITY_EXCELLENT_SCORE": 90,
    "CONTEXT_DATA_QUALITY_GOOD_SCORE": 75,
    "CONTEXT_DATA_QUALITY_MIN_SCORE": 50,
}

DQ_SETTING_NAMES = tuple(DEFAULT_DQ_PARAMS)


def settings_to_params(settings: Any) -> dict[str, Any]:
    """Copy Phase 20 settings into a plain params mapping with safe defaults."""
    params = {name: getattr(settings, name, default) for name, default in DEFAULT_DQ_PARAMS.items()}
    try:
        params["freshness_profiles"] = settings.freshness_profiles
        params["active_utc_windows"] = settings.active_utc_windows
        params["quality_weights"] = settings.quality_weights
    except (AttributeError, TypeError, ValueError):
        params["freshness_profiles"] = {"DEFAULT": (30.0, 90.0)}
        params["active_utc_windows"] = [(7, 16), (12, 21)]
        params["quality_weights"] = _default_weights()
    return params


def param(params: Mapping[str, Any] | None, name: str) -> Any:
    if params and params.get(name) is not None:
        return params[name]
    return DEFAULT_DQ_PARAMS[name]


def finite_float(value: Any) -> float | None:
    """Return a finite float or None; NaN and infinities are never accepted."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def parse_epoch(value: Any) -> float | None:
    """Parse numeric seconds/ms or ISO-8601 UTC into epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        current = value
        return current.timestamp() if current.tzinfo else current.replace(tzinfo=timezone.utc).timestamp()
    if isinstance(value, (int, float)):
        numeric = finite_float(value)
        if numeric is None:
            return None
        return numeric / 1000.0 if abs(numeric) > 1e11 else numeric
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None and math.isfinite(numeric):
        return numeric / 1000.0 if abs(numeric) > 1e11 else numeric
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        current = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.timestamp()


def iso_utc(epoch: float | None) -> str | None:
    if epoch is None or not math.isfinite(float(epoch)):
        return None
    return (
        datetime.fromtimestamp(float(epoch), timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_hour_windows(value: Any) -> list[tuple[int, int]]:
    """Parse ``start-end`` hour spans, accepting parsed or raw settings."""
    if isinstance(value, (list, tuple)):
        result: list[tuple[int, int]] = []
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                result.append((int(item[0]), int(item[1])))
        return result
    from ..config import _parse_hour_windows as _parse

    try:
        return _parse(value)
    except (TypeError, ValueError):
        return [(7, 16), (12, 21)]


def parse_profiles(value: Any) -> dict[str, tuple[float, float]]:
    """Parse symbol freshness profiles, accepting parsed or raw settings."""
    if isinstance(value, Mapping):
        return {
            str(key).upper(): (float(item[0]), float(item[1]))
            for key, item in value.items()
            if isinstance(item, (list, tuple)) and len(item) == 2
        }
    from ..config import _parse_freshness_profiles as _parse

    try:
        return _parse(value)
    except (TypeError, ValueError):
        return {"DEFAULT": (30.0, 90.0)}


def parse_weights(value: Any) -> dict[str, float]:
    """Parse quality weights, accepting parsed or raw settings."""
    if isinstance(value, Mapping):
        return {str(key): float(weight) for key, weight in value.items() if finite_float(weight) is not None}
    from ..config import _parse_quality_weights as _parse

    try:
        return _parse(value)
    except (TypeError, ValueError):
        return _default_weights()


def _default_weights() -> dict[str, float]:
    result: dict[str, float] = {}
    for item in DEFAULT_DQ_PARAMS["DQ_QUALITY_WEIGHTS"].split(","):
        name, _, weight = item.partition("=")
        result[name] = float(weight)
    return result


def profile_for_symbol(symbol: str, profiles: Mapping[str, tuple[float, float]]) -> tuple[float, float]:
    """Resolve the most specific symbol profile; exact names win over globs."""
    target = str(symbol or "").upper()
    if target and target in profiles:
        return profiles[target]
    patterns = sorted(
        (key for key in profiles if key != "DEFAULT"),
        key=lambda key: (-len(key), key),
    )
    for pattern in patterns:
        if target and fnmatch.fnmatch(target, pattern):
            return profiles[pattern]
    return profiles.get("DEFAULT", (30.0, 90.0))


def in_hour_window(dt: datetime, windows: list[tuple[int, int]]) -> bool:
    hour = dt.astimezone(timezone.utc).hour
    for start, end in windows:
        if start < end and start <= hour < end:
            return True
        if start >= end and (hour >= start or hour < end):
            return True
    return False


def is_weekend(epoch: float) -> bool:
    return datetime.fromtimestamp(epoch, timezone.utc).weekday() >= 5
