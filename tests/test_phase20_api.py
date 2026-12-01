"""Phase 20 API tests using the deterministic FakeMT5 fixture."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

HEADERS = {"X-API-Key": "test-api-key"}
FEED = "/api/v1/market/feed-health"
QUALITY = "/api/v1/market/quality/EURUSDm"
EVENTS = "/api/v1/market/reliability/events"


def test_feed_health_requires_api_key(app):
    with TestClient(app) as client:
        response = client.get(FEED)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_feed_health_envelope_request_id_and_status(app):
    with TestClient(app) as client:
        response = client.get(
            FEED, headers={**HEADERS, "X-Request-ID": "phase20-feed"}
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert response.headers["X-Request-ID"] == "phase20-feed"
    assert body["meta"]["request_id"] == "phase20-feed"
    data = body["data"]
    assert data["status"] in {"HEALTHY", "DEGRADED", "DOWN", "UNKNOWN"}
    assert data["lifecycle_state"] in {
        "INITIALIZING", "CONNECTING", "CONNECTED", "HEALTHY", "DEGRADED",
        "RECONNECTING", "DISCONNECTED", "ERROR",
    }
    assert "quality" in data and "score" in data["quality"]
    assert "not trade" in data["disclaimer"].lower()
    assert "mt5" in data and "collector" in data and "feed_activity" in data
    assert "recovery" in data


def test_quality_success_envelope_and_schema(app):
    with TestClient(app) as client:
        response = client.get(
            QUALITY,
            params={"timeframe": "M5", "lookback": 50},
            headers={**HEADERS, "X-Request-ID": "phase20-quality"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["meta"]["request_id"] == "phase20-quality"
    data = body["data"]
    assert data["symbol"] == "EURUSDm"
    assert data["timeframe"] == "M5"
    assert data["lookback"] == 50
    for key in ("quote", "freshness", "validation", "candle_integrity", "candle_gaps", "spread", "quality"):
        assert key in data
    assert data["quality"]["grade"] in {"EXCELLENT", "GOOD", "FAIR", "POOR", "UNUSABLE"}
    assert 0 <= data["quality"]["score"] <= 100
    assert "not trade" in data["disclaimer"].lower()
    assert data["meta"]["request_id"] == "phase20-quality"


def test_quality_optional_flags_and_bounds(app):
    with TestClient(app) as client:
        response = client.get(
            QUALITY,
            params={
                "include_candle_checks": "false",
                "include_quote_checks": "false",
                "include_spread_checks": "false",
            },
            headers=HEADERS,
        )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["candle_integrity"]["included"] is False
    assert data["spread"]["included"] is False
    assert "quote_checks_not_requested" in data["warnings"]

    with TestClient(app) as client:
        response = client.get(QUALITY, params={"lookback": 99999}, headers=HEADERS)
    assert response.status_code == 422


def test_quality_unknown_symbol_and_invalid_timeframe(app):
    with TestClient(app) as client:
        missing = client.get("/api/v1/market/quality/NOSUCHm", headers=HEADERS)
        invalid = client.get(
            QUALITY, params={"timeframe": "Z1"}, headers=HEADERS
        )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "SYMBOL_NOT_FOUND"
    assert invalid.status_code in {400, 422}


def test_events_endpoint_auth_filters_and_envelope(app):
    with TestClient(app) as client:
        assert client.get(EVENTS).status_code == 401
        triggered = client.get(
            QUALITY,
            params={"timeframe": "M1", "lookback": 20},
            headers={**HEADERS, "X-Request-ID": "phase20-event"},
        )
        assert triggered.status_code == 200
        response = client.get(
            EVENTS,
            params={"limit": 10, "event_type": "quote_stale"},
            headers={**HEADERS, "X-Request-ID": "phase20-events"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["meta"]["request_id"] == "phase20-events"
    assert isinstance(body["data"], list)
    assert all("event_type" in item for item in body["data"])


def test_events_invalid_filters(app):
    with TestClient(app) as client:
        severity = client.get(EVENTS, params={"severity": "BOGUS"}, headers=HEADERS)
        status = client.get(EVENTS, params={"status": "BOGUS"}, headers=HEADERS)
    assert severity.status_code == 400
    assert status.status_code == 400


def test_ready_additive_reliability_summary(app):
    with TestClient(app) as client:
        response = client.get("/api/v1/ready", headers=HEADERS)
    assert response.status_code == 200
    summary = response.json()["data"]["reliability"]
    assert "tracked_symbols" in summary
    assert "frozen_status" in summary
    assert "quality_score" in summary
    assert 0 <= summary["quality_score"] <= 100


def test_public_health_fields_unchanged(app):
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()["data"]
    for key in (
        "status", "api_status", "mt5_initialized", "terminal_connected",
        "broker_clock", "data_freshness", "last_successful_tick",
        "uptime_seconds", "api_version",
    ):
        assert key in data
    assert "reliability" not in data


def test_docs_and_env_alignment():
    root = Path(__file__).resolve().parents[1]
    env = (root / ".env.example").read_text(encoding="utf-8")
    assert "DISABLE_BACKGROUND" in env
    for setting in ("DQ_FRESHNESS_PROFILES", "DQ_FROZEN_WINDOW_SECONDS", "DQ_QUALITY_WEIGHTS"):
        assert setting in env
    doc = root / "docs" / "PHASE_20_DATA_QUALITY_RELIABILITY.md"
    assert doc.exists()
    text = doc.read_text(encoding="utf-8")
    assert "feed-health" in text and "quality/{symbol}" in text
    assert "NEXT_PUBLIC" not in text

    example = (root / "examples" / "python_client.py").read_text(encoding="utf-8")
    assert "feed_health" in example and "symbol_quality" in example
    ts = (root / "examples" / "nextjs_client.ts").read_text(encoding="utf-8")
    assert "fetchFeedHealth" in ts and "fetchSymbolQuality" in ts
    assert "NEXT_PUBLIC_API_KEY" not in ts
    assert "NEXT_PUBLIC_MT5_API_KEY" not in ts
