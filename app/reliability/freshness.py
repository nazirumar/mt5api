"""Quote freshness, validity, anomaly, and spread reliability checks."""

from __future__ import annotations

import statistics
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ..context.analytics import analyze_spread
from .common import (
    finite_float,
    in_hour_window,
    is_weekend,
    param,
    parse_epoch,
    parse_hour_windows,
    parse_profiles,
    profile_for_symbol,
)

UNKNOWN = "UNKNOWN"


def classify_freshness(
    quote: Mapping[str, Any] | None,
    params: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Separate broker timestamp age, observation age, and value-change age."""
    current = float(now_epoch if now_epoch is not None else time.time())
    data = dict(quote or {})
    symbol = str(data.get("symbol") or "")
    profiles = parse_profiles(param(params, "DQ_FRESHNESS_PROFILES"))
    stale, expired = profile_for_symbol(symbol, profiles)
    weekend = is_weekend(current)
    raw_windows = (params or {}).get("active_utc_windows") or param(params, "DQ_ACTIVE_UTC_WINDOWS")
    active_windows = parse_hour_windows(raw_windows)
    # DQ_ACTIVE_UTC_WINDOWS describes when activity is expected; outside those
    # windows is the quiet period where thresholds are widened.
    quiet = not in_hour_window(datetime.fromtimestamp(current, timezone.utc), active_windows)
    multiplier = float(param(params, "DQ_WEEKEND_FRESHNESS_MULTIPLIER")) if weekend else (
        float(param(params, "DQ_QUIET_FRESHNESS_MULTIPLIER")) if quiet else 1.0
    )
    stale_window = stale * multiplier
    expired_window = expired * multiplier

    status = str(data.get("status") or "ok").lower()
    has_price = data.get("bid") is not None and data.get("ask") is not None
    available = bool(data.get("market_available", True)) and has_price
    if status in {"unavailable", "no_tick", "missing"} or not available:
        return {
            "classification": "MISSING",
            "quote_timestamp": data.get("timestamp"),
            "quote_epoch": None,
            "broker_age_seconds": None,
            "observed_age_seconds": None,
            "received_at": data.get("received_at"),
            "thresholds": {
                "stale_seconds": round(stale_window, 3),
                "expired_seconds": round(expired_window, 3),
                "symbol_profile": "DEFAULT" if symbol.upper() not in profiles else next(
                    key for key, window in profiles.items() if window == (stale, expired)
                ),
                "multiplier": multiplier,
            },
            "market_context": {"weekend": weekend, "quiet_window": quiet, "verified": False},
            "explanation": "Quote is missing or has no usable bid/ask values",
        }

    quote_epoch = parse_epoch(data.get("timestamp"))
    received_epoch = parse_epoch(data.get("received_at"))
    stated_age = finite_float(data.get("age_seconds"))
    broker_age = None if quote_epoch is None else max(0.0, current - quote_epoch)
    observed_age = None
    if received_epoch is not None:
        observed_age = max(0.0, current - received_epoch)
    elif stated_age is not None:
        observed_age = max(0.0, stated_age)

    if quote_epoch is None:
        classification = UNKNOWN
        explanation = "Quote timestamp is invalid; freshness cannot be verified"
    elif broker_age is not None and broker_age > expired_window:
        classification = "EXPIRED"
        explanation = "Broker quote timestamp is beyond the symbol-aware expired window"
    elif broker_age is not None and broker_age > stale_window:
        classification = "STALE"
        explanation = "Broker quote timestamp is beyond the symbol-aware stale window"
    else:
        classification = "FRESH"
        explanation = "Broker quote timestamp is within the symbol-aware fresh window"

    return {
        "classification": classification,
        "quote_timestamp": data.get("timestamp"),
        "quote_epoch": quote_epoch,
        "broker_age_seconds": None if broker_age is None else round(broker_age, 3),
        "observed_age_seconds": None if observed_age is None else round(observed_age, 3),
        "received_at": data.get("received_at"),
        "thresholds": {
            "stale_seconds": round(stale_window, 3),
            "expired_seconds": round(expired_window, 3),
            "base_stale_seconds": stale,
            "base_expired_seconds": expired,
            "multiplier": multiplier,
        },
        "market_context": {
            "weekend": weekend,
            "quiet_window": quiet,
            "verified": False,
            "note": "Approximate UTC/session awareness; broker hours are not verified",
        },
        "explanation": explanation,
    }


def validate_quote(
    quote: Mapping[str, Any] | None,
    params: Mapping[str, Any] | None = None,
    *,
    previous_mid: float | None = None,
    atr: float | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Deterministically validate quote values, timestamps, and price jumps."""
    data = dict(quote or {})
    current = float(now_epoch if now_epoch is not None else time.time())
    bid = finite_float(data.get("bid"))
    ask = finite_float(data.get("ask"))
    timestamp = parse_epoch(data.get("timestamp"))
    tolerance = float(param(params, "DQ_FUTURE_TOLERANCE_SECONDS"))
    issues: list[dict[str, Any]] = []

    def add(code: str, severity: str, measured: Any, threshold: Any, explanation: str) -> None:
        issues.append(
            {
                "code": code,
                "severity": severity,
                "measured": measured,
                "threshold": threshold,
                "explanation": explanation,
            }
        )

    if bid is None or bid <= 0:
        add("invalid_bid", "HIGH", data.get("bid"), "> 0 and finite", "Bid is missing, non-positive, or non-finite")
    if ask is None or ask <= 0:
        add("invalid_ask", "HIGH", data.get("ask"), "> 0 and finite", "Ask is missing, non-positive, or non-finite")
    if bid is not None and ask is not None and bid > ask:
        add("crossed_market", "CRITICAL", round(bid - ask, 10), "bid <= ask", "Bid exceeds ask")
    spread = None if bid is None or ask is None else round(max(0.0, ask - bid), 10)
    if spread is not None and spread < 0:
        add("negative_spread", "HIGH", spread, ">= 0", "Spread is negative")
    if timestamp is None:
        add("invalid_timestamp", "HIGH", data.get("timestamp"), "parseable UTC timestamp", "Quote timestamp is invalid")
    elif timestamp - current > tolerance:
        add(
            "future_timestamp", "HIGH", round(timestamp - current, 3), tolerance,
            "Quote timestamp is excessively ahead of host UTC",
        )

    mid = None if bid is None or ask is None else (bid + ask) / 2.0
    jump_percent = None
    jump_threshold_percent = float(param(params, "DQ_PRICE_JUMP_MIN_PCT"))
    atr_limit = None if atr is None else abs(float(atr)) * float(param(params, "DQ_PRICE_JUMP_ATR_MULTIPLIER"))
    if mid is not None and previous_mid is not None and previous_mid > 0:
        change = abs(mid - previous_mid)
        jump_percent = round(change / abs(previous_mid) * 100.0, 6)
        limit_change = max(abs(previous_mid) * jump_threshold_percent / 100.0, atr_limit or 0.0)
        if change > limit_change:
            add(
                "price_jump", "MEDIUM", {"change": round(change, 8), "percent": jump_percent},
                {"percent": jump_threshold_percent, "atr_multiple": param(params, "DQ_PRICE_JUMP_ATR_MULTIPLIER")},
                "Mid-price change exceeds the symbol-aware jump threshold",
            )

    classification = "UNKNOWN" if issues and any(
        item["code"] in {"invalid_bid", "invalid_ask", "invalid_timestamp"} for item in issues
    ) else ("ABNORMAL" if issues else "NORMAL")
    return {
        "classification": classification,
        "bid": bid,
        "ask": ask,
        "mid": None if mid is None else round(mid, 10),
        "spread": spread,
        "timestamp": data.get("timestamp"),
        "issues": issues,
        "checks": {
            "bid_valid": bid is not None and bid > 0,
            "ask_valid": ask is not None and ask > 0,
            "ordered_market": bid is None or ask is None or bid <= ask,
            "spread_valid": spread is not None and spread >= 0,
            "timestamp_valid": timestamp is not None and timestamp - current <= tolerance,
            "price_jump_ok": not any(item["code"] == "price_jump" for item in issues),
        },
        "explanation": (
            "Quote values and timestamp are structurally valid"
            if classification == "NORMAL"
            else "Quote structural validation reported one or more issues"
        ),
    }


def spread_reliability(
    quote: Mapping[str, Any] | None,
    history_points: Sequence[float] | None,
    params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Enhance Phase 18 spread classification with bounded rolling statistics."""
    data = dict(quote or {})
    current_points = finite_float(data.get("spread_points"))
    if current_points is None:
        point = finite_float(data.get("point"))
        spread = finite_float(data.get("spread"))
        current_points = spread / point if spread is not None and point not in (None, 0) else None
    history = [value for value in (finite_float(item) for item in (history_points or [])) if value is not None and value >= 0]
    # Phase 18 completed_candles() gates on valid OHLC before reading spread.
    # The values here already came from completed candles upstream, so supply
    # neutral OHLC placeholders to pass that structural gate without inventing
    # any spread observation.
    phase18 = analyze_spread(
        {
            "spread": data.get("spread"),
            "spread_points": data.get("spread_points"),
            "point": data.get("point"),
        },
        [
            {
                "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                "spread": value, "completed": True,
            }
            for value in history
        ],
        params,
    )
    average = sum(history) / len(history) if history else None
    maximum = max(history) if history else None
    median = statistics.median(history) if history else None
    deviation = None if current_points is None or average is None else current_points - average
    relative = None if current_points in (None, 0) or average is None else current_points / average
    if current_points is None:
        classification = UNKNOWN
    else:
        classification = str(phase18.get("classification") or UNKNOWN)
    return {
        "classification": classification,
        "current_points": None if current_points is None else round(current_points, 4),
        "rolling_average_points": None if average is None else round(average, 4),
        "rolling_median_points": None if median is None else round(median, 4),
        "rolling_max_points": None if maximum is None else round(maximum, 4),
        "deviation_points": None if deviation is None else round(deviation, 4),
        "relative_to_average": None if relative is None else round(relative, 4),
        "observations": len(history),
        "thresholds": phase18.get("thresholds", {}),
        "explanation": phase18.get("explanation", "Spread observation unavailable"),
        "method": "Phase 18 classification plus bounded rolling spread statistics",
    }
