"""Phase 20: bounded tracker state, issue lifecycle, and frozen detection."""

from __future__ import annotations

import time

from app.config import Settings
from app.reliability.common import settings_to_params
from app.reliability.tracker import ReliabilityTracker


def _tracker(**overrides):
    params = settings_to_params(
        Settings(APP_ENV="test", API_KEY="test-api-key", DISABLE_BACKGROUND=True)
    )
    params.update(overrides)
    return ReliabilityTracker(params)


def test_bounded_observation_history():
    tracker = _tracker(DQ_MAX_OBSERVATIONS_PER_SYMBOL=5)
    now = 1_800_000_000.0
    for index in range(20):
        tracker.record_quote(
            "EURUSDm",
            {
                "bid": 1.0 + index * 0.0001,
                "ask": 1.0002 + index * 0.0001,
                "timestamp": "2026-01-01T00:00:00Z",
            },
            now + index,
        )
    snapshot = tracker.snapshot(now + 20)
    assert snapshot["symbols"]["EURUSDM"]["observations"] == 5


def test_frozen_detection_requires_observation_stall():
    tracker = _tracker(
        DQ_FROZEN_WINDOW_SECONDS=30,
        DQ_FROZEN_MIN_OBSERVATIONS=2,
        DQ_ACTIVE_UTC_WINDOWS="0-23",
        DQ_FROZEN_ALL_SYMBOLS_RATIO=1.0,
    )
    now = 1_800_000_000.0
    for symbol in ("EURUSD", "GBPUSD"):
        for index in range(3):
            tracker.record_quote(
                symbol,
                {"bid": 1.0, "ask": 1.0002, "timestamp": "2026-01-01T00:00:00Z"},
                now + index,
            )
    tracker.record_connection(True, now=now)
    not_frozen = tracker.detect_frozen(now + 5)
    assert not_frozen["status"] == "NOT_FROZEN"
    frozen = tracker.evaluate_frozen(now + 60)
    assert frozen["status"] == "FROZEN"
    assert frozen["affected_symbols"] == ["EURUSD", "GBPUSD"]


def test_frozen_does_not_trigger_from_unchanged_values_alone():
    tracker = _tracker(
        DQ_FROZEN_WINDOW_SECONDS=30,
        DQ_FROZEN_MIN_OBSERVATIONS=2,
        DQ_FROZEN_ALL_SYMBOLS_RATIO=1.0,
    )
    now = 1_800_000_000.0
    for index in range(4):
        tracker.record_quote(
            "EURUSD", {"bid": 1.0, "ask": 1.0002, "timestamp": "2026-01-01T00:00:00Z"}, now + index
        )
    assert tracker.detect_frozen(now + 5)["status"] in {"NOT_FROZEN", "UNKNOWN"}


def test_cooldown_dedupe_and_recovery_duration():
    tracker = _tracker(DQ_EVENT_COOLDOWN_SECONDS=60.0)
    first = tracker.record_issue("quote_stale", "MEDIUM", symbol="EURUSD", reason="stale", now=100.0)
    second = tracker.record_issue("quote_stale", "HIGH", symbol="EURUSD", reason="still stale", now=110.0)
    assert first is not None
    assert second is None
    recovery = tracker.recover_issue("quote_stale", symbol="EURUSD", reason="fresh", now=160.0)
    assert recovery is not None
    assert recovery["status"] == "RECOVERED"
    assert recovery["recovery"]["recovery_duration_seconds"] == 60.0
    after = tracker.record_issue("quote_stale", "MEDIUM", symbol="EURUSD", reason="stale again", now=200.0)
    assert after is not None


def test_connection_transitions_and_reconnect_metrics():
    # A zero cooldown lets each transition emit its own event; production uses
    # DQ_EVENT_COOLDOWN_SECONDS to deduplicate repeated transitions.
    tracker = _tracker(DQ_EVENT_COOLDOWN_SECONDS=0)
    tracker.record_connection(True, now=100.0)
    disconnect = tracker.record_connection(False, "disconnected", now=110.0)
    assert disconnect is not None
    tracker.record_reconnect_attempt(now=115.0)
    reconnect = tracker.record_connection(True, "reconnected", now=120.0)
    assert reconnect is not None
    snapshot = tracker.snapshot(130.0)
    assert snapshot["connection"]["interruptions"] == 1
    assert snapshot["connection"]["reconnect_attempts"] == 1
    assert snapshot["connection"]["uptime_seconds"] == 10.0
    assert snapshot["connection"]["recovery_state"] == "RECOVERED"


def test_event_drain_is_destructive_and_bounded():
    tracker = _tracker()
    for index in range(10):
        tracker.record_issue("quote_stale", "MEDIUM", symbol=f"S{index}", reason="stale", now=100.0 + index)
    assert tracker.has_events() is True
    drained = tracker.drain_events(limit=3)
    assert len(drained) == 3
    assert all("event_id" in item for item in drained)
    assert len(tracker.drain_events()) == 7
    assert tracker.has_events() is False
