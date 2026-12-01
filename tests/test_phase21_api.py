"""Phase 21 REST API tests using the deterministic FakeMT5 fixture."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

HEADERS = {"X-API-Key": "test-api-key"}
HISTORY = "/api/v1/history"


def test_history_endpoints_require_api_key(app):
    with TestClient(app) as client:
        endpoints = [
            ("GET", f"{HISTORY}/cache/coverage"),
            ("GET", f"{HISTORY}/cache/stats"),
            ("GET", f"{HISTORY}/candles/EURUSDm"),
            ("GET", f"{HISTORY}/gaps"),
            ("GET", f"{HISTORY}/repair/unknown"),
        ]
        for method, path in endpoints:
            assert client.request(method, path).status_code == 401
        assert client.post(f"{HISTORY}/repair", json={}).status_code == 401


def test_compatibility_candles_schema_is_unchanged(app):
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/candles/EURUSDm",
            params={"timeframe": "M1", "limit": 5},
            headers={**HEADERS, "X-Request-ID": "phase21-compat"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["meta"]["request_id"] == "phase21-compat"
    assert response.headers["X-Request-ID"] == "phase21-compat"
    data = body["data"]
    assert set(data) == {"symbol", "timeframe", "count", "limit", "candles", "source"}
    assert data["symbol"] == "EURUSDm"
    assert data["timeframe"] == "M1"
    assert 0 < len(data["candles"]) <= 5
    assert set(data["candles"][0]) >= {"time", "epoch", "open", "high", "low", "close", "completed"}


def test_history_candles_adds_metadata_without_changing_compatibility_shape(app):
    with TestClient(app) as client:
        legacy = client.get(
            "/api/v1/candles/EURUSDm", params={"timeframe": "M1", "limit": 5}, headers=HEADERS
        ).json()["data"]
        response = client.get(
            f"{HISTORY}/candles/EURUSDm",
            params={"timeframe": "M1", "limit": 5},
            headers={**HEADERS, "X-Request-ID": "phase21-history"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["meta"]["request_id"] == "phase21-history"
    data = body["data"]
    assert set(data) == {"result", "metadata"}
    assert data["result"] == legacy
    metadata = data["metadata"]
    for key in (
        "cache_enabled", "data_source", "cache_hit", "cache_hit_ratio",
        "fetch_occurred", "fetch_duration_seconds", "fetch_error",
        "cache_updated_at", "gap_status", "rejection_reasons", "warnings",
        "schema_version", "stored",
    ):
        assert key in metadata
    assert metadata["data_source"] in {"CACHE", "MT5", "MIXED"}
    assert metadata["schema_version"].endswith("history-v1")


def test_history_range_request_returns_real_candles_only(app):
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=2)
    with TestClient(app) as client:
        response = client.get(
            f"{HISTORY}/candles/XAUUSDm",
            params={
                "timeframe": "M5",
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
            headers=HEADERS,
        )
    assert response.status_code == 200
    candles = response.json()["data"]["result"]["candles"]
    assert candles
    assert all(item["epoch"] > 0 for item in candles)


def test_coverage_stats_and_gaps_envelopes(app):
    with TestClient(app) as client:
        client.get("/api/v1/candles/EURUSDm", params={"timeframe": "M1", "limit": 5}, headers=HEADERS)
        coverage = client.get(
            f"{HISTORY}/cache/coverage",
            params={"symbol": "EURUSDm", "timeframe": "M1"},
            headers={**HEADERS, "X-Request-ID": "phase21-coverage"},
        )
        stats = client.get(f"{HISTORY}/cache/stats", headers=HEADERS)
        gaps = client.get(f"{HISTORY}/gaps", headers=HEADERS)
    assert coverage.status_code == 200
    assert coverage.json()["meta"]["request_id"] == "phase21-coverage"
    rows = coverage.json()["data"]
    assert rows
    assert rows[0]["symbol"] == "EURUSDm"
    assert "expected_coverage" in rows[0]
    assert stats.status_code == 200
    assert stats.json()["data"]["total_cached_candles"] > 0
    assert stats.json()["data"]["maintenance"]["dry_run"] is True
    assert gaps.status_code == 200
    assert isinstance(gaps.json()["data"], list)


def test_repair_request_status_and_validation(app):
    start = datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    end = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    with TestClient(app) as client:
        created = client.post(
            f"{HISTORY}/repair",
            json={"symbol": "EURUSDm", "timeframe": "M5", "start": start, "end": end},
            headers={**HEADERS, "X-Request-ID": "phase21-repair"},
        )
        assert created.status_code == 200
        body = created.json()
        assert body["meta"]["request_id"] == "phase21-repair"
        result = body["data"]
        assert result["queued"] is False  # DISABLE_BACKGROUND=true in tests
        job = result["job"]
        assert job["status"] in {"PENDING", "SKIPPED"}
        assert job["priority"] >= 0

        status = client.get(
            f"{HISTORY}/repair/{job['job_id']}",
            headers={**HEADERS, "X-Request-ID": "phase21-job"},
        )
        assert status.status_code == 200
        assert status.json()["meta"]["request_id"] == "phase21-job"
        assert status.json()["data"]["job_id"] == job["job_id"]

        duplicate = client.post(
            f"{HISTORY}/repair",
            json={"symbol": "EURUSDm", "timeframe": "M5", "start": start, "end": end},
            headers=HEADERS,
        )
        assert duplicate.status_code == 200
        assert duplicate.json()["data"]["duplicate"] is True

        unknown = client.get(f"{HISTORY}/repair/not-a-job", headers=HEADERS)
        assert unknown.status_code == 400


def test_history_invalid_inputs_are_rejected(app):
    with TestClient(app) as client:
        bad_timeframe = client.get(
            f"{HISTORY}/candles/EURUSDm", params={"timeframe": "Z1"}, headers=HEADERS
        )
        bad_limit = client.get(
            f"{HISTORY}/candles/EURUSDm", params={"limit": 0}, headers=HEADERS
        )
        bad_status = client.get(f"{HISTORY}/gaps", params={"status": "BOGUS"}, headers=HEADERS)
        bad_severity = client.get(f"{HISTORY}/gaps", params={"severity": "BOGUS"}, headers=HEADERS)
    assert bad_timeframe.status_code in {400, 422}
    assert bad_limit.status_code == 422
    assert bad_status.status_code == 400
    assert bad_severity.status_code == 400


def test_repair_bounds_and_symbol_sanitization(app):
    start = datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    end = datetime(2026, 1, 20, 8, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    with TestClient(app) as client:
        oversized = client.post(
            f"{HISTORY}/repair",
            json={"symbol": "EURUSDm", "timeframe": "M5", "start": start, "end": end},
            headers=HEADERS,
        )
        bad_symbol = client.post(
            f"{HISTORY}/repair",
            json={"symbol": "EURUSD;DROP", "timeframe": "M5", "start": start, "end": end},
            headers=HEADERS,
        )
    assert oversized.status_code == 400
    assert bad_symbol.status_code == 422


def test_unknown_symbol_reports_broker_error_not_fabricated_data(app):
    with TestClient(app) as client:
        response = client.get(f"{HISTORY}/candles/NOSUCHm", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SYMBOL_NOT_FOUND"


def test_examples_and_docs_have_no_browser_api_keys():
    root = Path(__file__).resolve().parents[1]
    python_example = (root / "examples" / "python_client.py").read_text(encoding="utf-8")
    ts_example = (root / "examples" / "nextjs_client.ts").read_text(encoding="utf-8")
    doc = (root / "docs" / "PHASE_21_HISTORICAL_CACHE_AND_GAP_REPAIR.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")

    assert "history_candles" in python_example
    assert "request_history_repair" in python_example
    assert "fetchHistoryCoverage" in ts_example
    assert "requestHistoryRepair" in ts_example
    assert "NEXT_PUBLIC_API_KEY" not in python_example + ts_example + doc + readme
    assert "NEXT_PUBLIC_MT5_API_KEY" not in python_example + ts_example + doc + readme
    assert "history/candles" in readme
    assert "no live broker" in doc.lower()
