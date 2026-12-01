"""Phase 20: deterministic candle integrity and gap checks."""

from __future__ import annotations

import math
import time

from app.config import Settings
from app.reliability.candles import analyze_candle_integrity, detect_candle_gaps
from app.reliability.common import settings_to_params


def _params(**overrides):
    params = settings_to_params(
        Settings(APP_ENV="test", API_KEY="test-api-key", DISABLE_BACKGROUND=True)
    )
    params.update(overrides)
    return params


def _candle(epoch, open_=1.0, high=1.2, low=0.9, close=1.1, completed=True):
    return {
        "epoch": epoch,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "completed": completed,
    }


def test_valid_candle_integrity():
    now = int(time.time())
    candles = [_candle(now - 300), _candle(now - 240, 1.1, 1.3, 1.0, 1.2)]
    result = analyze_candle_integrity(candles, "M5", _params(), now)
    assert result["integrity_valid"] is True
    assert result["duplicate_count"] == 0
    assert result["out_of_order_count"] == 0
    assert result["completion_counts"]["COMPLETED"] == 2


def test_invalid_ohlc_and_non_finite_values():
    now = int(time.time())
    candles = [
        _candle(now - 300, high=0.5, low=2.0),
        _candle(now - 240, open_=float("nan")),
        _candle(now - 180, close=float("inf")),
    ]
    result = analyze_candle_integrity(candles, "M5", _params(), now)
    assert result["integrity_valid"] is False
    assert result["invalid_ohlc_count"] >= 1
    assert result["non_finite_count"] >= 2


def test_duplicate_out_of_order_and_future_candles():
    now = int(time.time())
    candles = [
        _candle(now - 300),
        _candle(now - 300),
        _candle(now - 360),
        _candle(now + 3600),
    ]
    result = analyze_candle_integrity(candles, "M5", _params(), now)
    assert result["duplicate_count"] == 1
    assert result["out_of_order_count"] == 1
    assert result["future_count"] == 1
    assert result["integrity_valid"] is False


def test_forming_candles_separated():
    now = int(time.time())
    candles = [_candle(now - 300, completed=True), _candle(now - 240, completed=False)]
    result = analyze_candle_integrity(candles, "M5", _params(), now)
    assert result["completion_counts"]["FORMING"] == 1
    assert result["integrity_valid"] is True


def test_gap_detection_and_severity():
    base = 1_800_000_000
    base -= base % 300
    # An all-day active window makes gaps inside it suspicious.
    params = _params(DQ_ACTIVE_UTC_WINDOWS="0-23", DQ_GAP_LOW_MULTIPLIER=1)
    # Missing one M5 interval between two candles (900s apart).
    candles = [{"epoch": base}, {"epoch": base + 900}]
    gaps = detect_candle_gaps(candles, "M5", params, base + 900)
    assert gaps["gap_count"] == 1
    assert gaps["gaps"][0]["missing_interval_count"] == 2
    assert gaps["maximum_severity"] in {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
    continuous = detect_candle_gaps([{"epoch": base}, {"epoch": base + 300}], "M5", params, base + 300)
    assert continuous["gap_count"] == 0
    assert continuous["checks"]["continuous"] is True


def test_gap_expected_weekend_and_quiet_window():
    # Friday 23:55 UTC to Monday 00:05 UTC should be treated as expected.
    friday = 1_800_000_000
    while __import__("datetime").datetime.fromtimestamp(friday, __import__("datetime").timezone.utc).weekday() != 4:
        friday += 86400
    friday -= friday % 300
    monday = friday + 2 * 86400 + 600
    params = _params(DQ_ACTIVE_UTC_WINDOWS="7-16")
    gaps = detect_candle_gaps([{"epoch": friday}, {"epoch": monday}], "M5", params, monday)
    assert gaps["gaps"]
    assert gaps["gaps"][0]["likely_expected"] is True
    assert gaps["gaps"][0]["severity"] == "INFO"
    assert gaps["suspicious_gap_count"] == 0


def test_gap_result_serializable():
    base = 1_800_000_000 - (1_800_000_000 % 300)
    gaps = detect_candle_gaps([{"epoch": base}, {"epoch": base + 1200}], "M5", _params(), base + 1200)
    assert math.isfinite(float(gaps["gap_count"]))
    assert isinstance(gaps["gaps"], list)
