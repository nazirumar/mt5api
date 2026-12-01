"""Phase 20 orchestration, persistence, and architecture guards."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.database.repositories import recent_events


def test_evaluate_flushes_connection_events_to_existing_sqlite_table(app):
    with TestClient(app) as client:
        ctx = app.state.context
        # Startup seeds a connected state; force one transition before evaluate.
        ctx.reliability_tracker.record_connection(False, "test disconnect")
        result = ctx.reliability_engine.evaluate()
        assert result["connected"] is True  # mocked MT5 reports a live terminal
        rows = recent_events(
            ctx.database["session_factory"], limit=100, kind="reliability"
        )
        assert any(
            str(row.get("details", {}).get("event_type")) in {
                "mt5_disconnected", "mt5_reconnected"
            }
            for row in rows
        )
        assert all("request_id" in row["details"] or row["details"].get("request_id") is None
                   for row in rows)


def test_reliability_events_filter_by_symbol_and_severity(app):
    with TestClient(app) as client:
        ctx = app.state.context
        tracker = ctx.reliability_tracker
        tracker.record_issue(
            "quote_anomaly", "HIGH", symbol="EURUSDm", reason="test high"
        )
        tracker.record_issue(
            "quote_anomaly", "LOW", symbol="XAUUSDm", reason="test low"
        )
        rows = ctx.reliability_engine.reliability_events(
            limit=50, symbol="EURUSDm", severity="HIGH"
        )
    assert rows
    assert all(row["symbol"] == "EURUSDm" and row["severity"] == "HIGH" for row in rows)
    assert all(row["event_type"] == "quote_anomaly" for row in rows)


def test_reliability_summary_is_bounded(app):
    with TestClient(app) as client:
        summary = app.state.context.reliability_engine.reliability_summary()
    assert summary["frozen_status"] in {"FROZEN", "NOT_FROZEN", "UNKNOWN"}
    assert 0 <= summary["quality_score"] <= 100
    assert summary["tracked_symbols"] >= 0


def test_reliability_modules_never_call_metatrader_directly():
    root = Path(__file__).resolve().parents[1] / "app" / "reliability"
    files = sorted(root.glob("*.py"))
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "import MetaTrader5" not in text
        assert "from MetaTrader5" not in text


def test_no_new_reliability_database_models():
    models = (
        Path(__file__).resolve().parents[1] / "app" / "database" / "models.py"
    ).read_text(encoding="utf-8")
    assert "Reliability" not in models
    assert "class ServiceEvent" in models
