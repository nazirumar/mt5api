"""Phase 20: deterministic quote freshness, validity, and spread checks."""

from __future__ import annotations

import math
import time

from app.reliability.common import (
    parse_profiles,
    profile_for_symbol,
    settings_to_params,
)
from app.reliability.freshness import (
    classify_freshness,
    spread_reliability,
    validate_quote,
)
from app.config import Settings


def _params(**overrides):
    params = settings_to_params(
        Settings(APP_ENV="test", API_KEY="test-api-key", DISABLE_BACKGROUND=True)
    )
    params.update(overrides)
    return params


def test_profile_resolution_prefers_exact_then_longest_glob():
    profiles = parse_profiles("DEFAULT=30:90,EUR*=20:60,EURUSD=5:10")
    assert profile_for_symbol("EURUSD", profiles) == (5.0, 10.0)
    assert profile_for_symbol("EURUSDm", profiles) == (20.0, 60.0)
    assert profile_for_symbol("XAUUSDm", profiles) == (30.0, 90.0)


def test_freshness_fresh_stale_expired_and_missing():
    params = _params(DQ_FRESHNESS_PROFILES="DEFAULT=30:90,EUR*=20:60")
    now = 1_800_000_000.0
    quote = {
        "symbol": "EURUSDm",
        "bid": 1.08,
        "ask": 1.081,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "market_available": True,
    }
    assert classify_freshness(quote, params, now)["classification"] == "FRESH"
    stale_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 40))
    assert classify_freshness({**quote, "timestamp": stale_ts}, params, now)["classification"] == "STALE"
    expired_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 100))
    assert classify_freshness({**quote, "timestamp": expired_ts}, params, now)["classification"] == "EXPIRED"
    assert classify_freshness({**quote, "bid": None, "ask": None}, params, now)["classification"] == "MISSING"


def test_freshness_unknown_timestamp_and_quiet_multiplier():
    params = _params(DQ_FRESHNESS_PROFILES="DEFAULT=30:90", DQ_QUIET_FRESHNESS_MULTIPLIER=4.0)
    now = 1_800_000_000.0
    quote = {"symbol": "XAUUSDm", "bid": 2300.0, "ask": 2300.2, "timestamp": "invalid"}
    result = classify_freshness(quote, params, now)
    assert result["classification"] == "UNKNOWN"
    assert "multiplier" in result["thresholds"]


def test_validate_quote_detects_invalid_and_crossed_markets():
    params = _params()
    now = 1_800_000_000.0
    bad = validate_quote({"bid": -1, "ask": 0, "timestamp": "invalid"}, params, now_epoch=now)
    assert bad["classification"] == "UNKNOWN"
    codes = {item["code"] for item in bad["issues"]}
    assert {"invalid_bid", "invalid_ask", "invalid_timestamp"} <= codes
    crossed = validate_quote(
        {"bid": 1.2, "ask": 1.1, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))},
        params,
        now_epoch=now,
    )
    assert any(item["code"] == "crossed_market" for item in crossed["issues"])


def test_validate_quote_future_timestamp_and_price_jump():
    params = _params(DQ_FUTURE_TOLERANCE_SECONDS=5.0, DQ_PRICE_JUMP_MIN_PCT=1.0)
    now = 1_800_000_000.0
    future_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 30))
    result = validate_quote(
        {"bid": 1.0, "ask": 1.0002, "timestamp": future_ts},
        params,
        now_epoch=now,
    )
    assert any(item["code"] == "future_timestamp" for item in result["issues"])
    jump = validate_quote(
        {"bid": 1.0, "ask": 1.0002, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))},
        params,
        previous_mid=1.5,
        now_epoch=now,
    )
    assert any(item["code"] == "price_jump" for item in jump["issues"])


def test_validate_quote_rejects_nan_and_infinity():
    result = validate_quote(
        {"bid": float("nan"), "ask": float("inf"), "timestamp": None},
        _params(),
        now_epoch=1_800_000_000.0,
    )
    assert result["bid"] is None
    assert result["ask"] is None
    assert result["classification"] == "UNKNOWN"


def test_spread_reliability_uses_bounded_history():
    params = _params(CONTEXT_SPREAD_ELEVATED_RATIO=1.5, CONTEXT_SPREAD_ABNORMAL_RATIO=3.0)
    quote = {"spread_points": 12.0, "point": 0.00001, "spread": 0.00012}
    normal = spread_reliability(quote, [10.0, 10.5, 11.0], params)
    assert normal["classification"] in {"NORMAL", "ELEVATED"}
    assert normal["observations"] == 3
    assert normal["rolling_average_points"] is not None
    abnormal = spread_reliability({**quote, "spread_points": 60.0}, [10.0, 10.5, 11.0], params)
    assert abnormal["classification"] == "ABNORMAL"
    unknown = spread_reliability({"bid": 1.0, "ask": 1.1}, [], params)
    assert unknown["classification"] == "UNKNOWN"
    assert math.isfinite(float(unknown["observations"]))
