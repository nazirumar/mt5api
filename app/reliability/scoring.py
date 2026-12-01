"""Transparent, non-predictive reliability scoring."""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from .common import finite_float, param, parse_weights


def score_reliability(
    checks: Mapping[str, bool],
    params: Mapping[str, Any] | None = None,
    *,
    critical_failures: Iterable[str] = (),
    warnings: Iterable[str] = (),
    missing_data: Iterable[str] = (),
) -> dict[str, Any]:
    """Compute a 0-100 reliability score with explicit severity overrides."""
    weights = parse_weights((params or {}).get("quality_weights") or param(params, "DQ_QUALITY_WEIGHTS"))
    performed = [name for name in weights if name in checks]
    total_weight = sum(weights[name] for name in performed)
    passed_weight = sum(weights[name] for name in performed if bool(checks[name]))
    coverage = len(performed) / len(weights) if weights else 0.0
    weighted = (passed_weight / total_weight * 100.0) if total_weight else 0.0
    score = int(max(0.0, min(100.0, round(weighted * coverage))))
    failed = [name for name in performed if not bool(checks[name])]
    not_performed = [name for name in weights if name not in checks]
    critical = [name for name in critical_failures if name in checks and not bool(checks[name])]
    critical.extend(name for name in critical_failures if name not in checks)
    unusable = bool(critical) or coverage < 0.5 or not math.isfinite(score)

    excellent = int(param(params, "CONTEXT_DATA_QUALITY_EXCELLENT_SCORE"))
    good = int(param(params, "CONTEXT_DATA_QUALITY_GOOD_SCORE"))
    minimum = int(param(params, "CONTEXT_DATA_QUALITY_MIN_SCORE"))
    if unusable:
        grade = "UNUSABLE"
    elif score >= excellent:
        grade = "EXCELLENT"
    elif score >= good:
        grade = "GOOD"
    elif score >= minimum:
        grade = "FAIR"
    else:
        grade = "POOR"

    all_warnings = list(warnings)
    if critical:
        all_warnings.append("Critical reliability failure forces UNUSABLE: " + ", ".join(sorted(set(critical))))
    if not_performed:
        all_warnings.append("Some reliability checks were not performed: " + ", ".join(not_performed))

    explanation = (
        f"weighted_pass_rate={0.0 if not total_weight else round(passed_weight / total_weight, 4)}; "
        f"coverage={round(coverage, 4)}; score=round(weighted_pass_rate*coverage*100)={score}; "
        f"critical_overrides={sorted(set(critical))}"
    )
    return {
        "score": score,
        "grade": grade,
        "usable": not unusable,
        "checks": dict(checks),
        "weights": weights,
        "passed_checks": [name for name in performed if bool(checks[name])],
        "failed_checks": failed,
        "not_performed": not_performed,
        "critical_failures": sorted(set(critical)),
        "warnings": all_warnings,
        "missing_data": list(missing_data),
        "explanation": explanation,
        "method": "Weighted check pass rate multiplied by executed-check coverage",
        "disclaimer": "Data reliability only; not trade confidence, win probability, or a market forecast.",
    }


def grade_thresholds(params: Mapping[str, Any] | None = None) -> dict[str, float]:
    return {
        "excellent": float(param(params, "CONTEXT_DATA_QUALITY_EXCELLENT_SCORE")),
        "good": float(param(params, "CONTEXT_DATA_QUALITY_GOOD_SCORE")),
        "fair": float(param(params, "CONTEXT_DATA_QUALITY_MIN_SCORE")),
    }


def safe_score(value: Any) -> float | None:
    numeric = finite_float(value)
    return None if numeric is None else max(0.0, min(100.0, numeric))
