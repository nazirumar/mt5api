"""Phase 20: transparent, deterministic reliability scoring."""

from __future__ import annotations

from app.config import Settings
from app.reliability.common import settings_to_params
from app.reliability.scoring import grade_thresholds, safe_score, score_reliability


def _params(**overrides):
    params = settings_to_params(
        Settings(APP_ENV="test", API_KEY="test-api-key", DISABLE_BACKGROUND=True)
    )
    params.update(overrides)
    return params


def test_perfect_score_excellent():
    checks = {name: True for name in settings_to_params(Settings(APP_ENV="test", API_KEY="k"))["quality_weights"]}
    result = score_reliability(checks, _params())
    assert result["score"] == 100
    assert result["grade"] == "EXCELLENT"
    assert result["usable"] is True
    assert "weight" in result["explanation"]
    assert "not trade" in result["disclaimer"].lower()


def test_partial_coverage_reduces_score_and_warns():
    result = score_reliability({"mt5_connected": True, "quote_available": True}, _params())
    assert 0 < result["score"] < 100
    assert result["not_performed"]
    assert any("not performed" in warning.lower() for warning in result["warnings"])


def test_critical_failure_forces_unusable():
    checks = {name: True for name in settings_to_params(Settings(APP_ENV="test", API_KEY="k"))["quality_weights"]}
    checks["mt5_connected"] = False
    result = score_reliability(checks, _params(), critical_failures=["mt5_connected"])
    assert result["grade"] == "UNUSABLE"
    assert result["usable"] is False
    assert "mt5_connected" in result["critical_failures"]


def test_grades_follow_configured_thresholds():
    params = _params()
    thresholds = grade_thresholds(params)
    assert thresholds["excellent"] >= thresholds["good"] >= thresholds["fair"]
    checks = {"mt5_connected": True, "quote_available": True, "quote_fresh": True}
    result = score_reliability(checks, params)
    assert result["grade"] in {"EXCELLENT", "GOOD", "FAIR", "POOR", "UNUSABLE"}


def test_safe_score_bounds_and_rejects_nan():
    assert safe_score(-5) == 0.0
    assert safe_score(250) == 100.0
    assert safe_score(float("nan")) is None
    assert safe_score(None) is None
