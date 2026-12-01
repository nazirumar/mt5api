"""Orchestration engine for deterministic feed reliability reporting.

This engine never contacts MT5 directly. It reads existing services (manager,
collector, context engine, quote cache) and the bounded in-memory tracker, and
it persists only reliability transitions through the existing ServiceEvent
repository. All analysis is deterministic and read-only.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Mapping

from ..context import analytics
from ..core.context import get_request_id
from ..database.repositories import prune_events, record_event, recent_events
from ..mt5.timeframes import normalize_timeframe
from .candles import analyze_candle_integrity, detect_candle_gaps
from .common import (
    finite_float,
    iso_utc,
    param,
    settings_to_params,
)
from .freshness import classify_freshness, spread_reliability, validate_quote
from .scoring import score_reliability
from .tracker import ReliabilityTracker

UNKNOWN = "UNKNOWN"


class ReliabilityEngine:
    """Derive global/per-symbol reliability reports from existing observations."""

    def __init__(
        self,
        settings: Any,
        tracker: ReliabilityTracker,
        manager: Any,
        collector: Any,
        context_engine: Any,
        subscriptions: Any,
        session_factory: Any,
    ) -> None:
        self.settings = settings
        self.tracker = tracker
        self.manager = manager
        self.collector = collector
        self.context_engine = context_engine
        self.subscriptions = subscriptions
        self.session_factory = session_factory
        self._params = settings_to_params(settings)
        # Merge Phase 18 thresholds so spread assessment honours the same
        # configured values as the market context engine.
        for name, value in analytics.settings_to_params(settings).items():
            self._params.setdefault(name, value)

    def _now(self) -> float:
        return time.time()

    def _connected(self) -> bool:
        try:
            return bool(self.manager.is_connected())
        except Exception:
            return False

    def _manager_health(self) -> dict[str, Any]:
        try:
            return dict(self.manager.health())
        except Exception:
            return {}

    # ------------------------------------------------------------------
    # Lifecycle / evaluation
    # ------------------------------------------------------------------
    def evaluate(self, now: float | None = None) -> dict[str, Any]:
        """Run deterministic lifecycle checks and emit transition events."""
        current = float(now if now is not None else self._now())
        connected = self._connected()
        self.tracker.record_connection(connected, now=current)
        frozen = self.tracker.evaluate_frozen(current)
        self.flush_events()
        return {
            "connected": connected,
            "frozen": frozen,
            "evaluated_at": iso_utc(current),
        }

    def flush_events(self) -> int:
        """Persist and fan out queued reliability events; return the count."""
        events = self.tracker.drain_events()
        for event in events:
            severity = str(event.get("severity") or "INFO").upper()
            level = "ERROR" if severity in {"CRITICAL", "HIGH"} else (
                "WARNING" if severity == "MEDIUM" else "INFO"
            )
            details = {
                "event_type": event.get("event_type"),
                "severity": severity,
                "symbol": event.get("symbol"),
                "timeframe": event.get("timeframe"),
                "status": event.get("status"),
                "reason": event.get("reason"),
                "event_id": event.get("event_id"),
                "details": event.get("details", {}),
                "recovery": event.get("recovery"),
            }
            record_event(
                self.session_factory,
                "reliability",
                str(event.get("reason") or event.get("event_type") or "Reliability event"),
                level=level,
                details=details,
            )
            self._publish(event)
            self._event_for_freshness(event)
        if events:
            try:
                prune_events(
                    self.session_factory,
                    int(param(self._params, "DQ_EVENT_RETENTION_HOURS")),
                    kind="reliability",
                )
            except Exception:  # pragma: no cover - diagnostics are best-effort
                pass
        return len(events)

    def _event_for_freshness(self, event: dict[str, Any]) -> None:
        """No-op hook kept explicit; event timestamps are already sanitized."""
        return None

    def _publish(self, event: dict[str, Any]) -> None:
        """Publish sanitized reliability events to opted-in WebSocket clients."""
        if not hasattr(self.subscriptions, "has_reliability_subscribers"):
            return
        try:
            if not self.subscriptions.has_reliability_subscribers():
                return
            payload = {
                "type": "reliability_event",
                "data": {
                    "event_id": event.get("event_id"),
                    "event_type": event.get("event_type"),
                    "severity": event.get("severity"),
                    "symbol": event.get("symbol"),
                    "timeframe": event.get("timeframe"),
                    "status": event.get("status"),
                    "detected_at": event.get("detected_at"),
                    "reason": event.get("reason"),
                    "details": event.get("details", {}),
                    "recovery": event.get("recovery"),
                },
            }
            if hasattr(self.subscriptions, "publish_reliability"):
                self.subscriptions.publish_reliability(payload)
            elif hasattr(self.subscriptions, "publish_all"):
                self.subscriptions.publish_all(payload)
        except Exception:  # pragma: no cover - fan-out must never break persistence
            pass

    # ------------------------------------------------------------------
    # Global feed health
    # ------------------------------------------------------------------
    def feed_health(self, now: float | None = None) -> dict[str, Any]:
        """Global reliability classification distinct from terminal connectivity."""
        current = float(now if now is not None else self._now())
        health = self._manager_health()
        initialized = bool(health.get("initialized"))
        connected = self._connected() or bool(health.get("terminal_connected"))
        tracker_snapshot = self.tracker.snapshot(current)
        collector_stats = self.collector.stats() if self.collector is not None else {}
        frozen = self.tracker.detect_frozen(current)
        warnings = list(tracker_snapshot.get("open_issues", []))

        connected_check = initialized and connected
        collector_check = bool(collector_stats.get("poll_count", 0) > 0) or bool(
            tracker_snapshot.get("collector", {}).get("polls", 0) > 0
        )
        observations = int(tracker_snapshot.get("tracked_symbols", 0))
        feed_activity_check = observations > 0 and not bool(
            frozen.get("status") == "FROZEN"
        )
        freshness_check = observations > 0 and self._cache_has_fresh_quotes()
        integrity_check = not any(
            str(item.get("event_type")) in {"mt5_disconnected", "feed_stalled"}
            for item in warnings
        )

        checks = {
            "mt5_connected": connected_check,
            "collector_active": collector_check,
            "feed_activity": feed_activity_check,
            "quote_fresh": freshness_check,
            "no_critical_issue": integrity_check,
        }
        critical: list[str] = []
        if not connected_check:
            critical.append("mt5_connected")
        if frozen.get("status") == "FROZEN":
            critical.append("feed_activity")
        score = score_reliability(
            checks,
            self._params,
            critical_failures=critical,
            warnings=[str(item.get("event_type")) for item in warnings],
            missing_data=[] if observations else ["no_symbol_observations"],
        )

        if not connected_check or (observations and not self._cache_has_fresh_quotes() and frozen.get("status") == "FROZEN"):
            status = "DOWN"
        elif observations == 0:
            status = "UNKNOWN"
        elif not all([collector_check, feed_activity_check, freshness_check, integrity_check]):
            status = "DEGRADED"
        else:
            status = "HEALTHY"

        symbol_summary = [
            {
                "symbol": symbol,
                "observation_age_seconds": details.get("observation_age_seconds"),
                "last_observed_at": details.get("last_observed_at"),
                "seconds_since_value_change": details.get("seconds_since_value_change"),
            }
            for symbol, details in sorted(tracker_snapshot.get("symbols", {}).items())
        ]
        uptime = tracker_snapshot.get("connection", {}).get("uptime_seconds")
        return {
            "generated_at": iso_utc(current),
            "status": status,
            "lifecycle_state": self._lifecycle_state(
                status,
                connected,
                frozen,
                initialized=initialized,
                recovery_state=tracker_snapshot.get("connection", {}).get("recovery_state"),
            ),
            "mt5": {
                "initialized": initialized,
                "connected": connected,
                "last_success": health.get("last_success"),
                "reconnect_attempts": health.get("reconnect_attempts"),
            },
            "collector": {
                "running": bool(collector_stats.get("running")),
                "poll_count": collector_stats.get("poll_count"),
                "last_poll_at": collector_stats.get("last_poll_at"),
                "last_error": collector_stats.get("last_error"),
            },
            "feed_activity": {
                "symbols_tracked": observations,
                "frozen": frozen,
                "symbols": symbol_summary[:50],
            },
            "recovery": {
                "state": tracker_snapshot.get("connection", {}).get("recovery_state"),
                "interruptions": tracker_snapshot.get("connection", {}).get("interruptions"),
                "last_reconnect_attempt": iso_utc(
                    tracker_snapshot.get("connection", {}).get("last_reconnect_attempt")
                ),
                "uptime_seconds": uptime,
            },
            "open_issues": warnings,
            "quality": score,
            "broker_clock": self._broker_clock(),
            "warnings": [str(item.get("event_type")) for item in warnings],
            "disclaimer": (
                "Feed reliability only; not trade confidence, win probability, "
                "or a market forecast."
            ),
        }

    def _lifecycle_state(
        self,
        status: str,
        connected: bool,
        frozen: Mapping[str, Any],
        *,
        initialized: bool = True,
        recovery_state: Any = None,
    ) -> str:
        if not initialized:
            return "INITIALIZING"
        if not connected:
            return "RECONNECTING" if recovery_state == "RECONNECTING" else "DISCONNECTED"
        if frozen.get("status") == "FROZEN":
            return "DEGRADED"
        if status == "HEALTHY":
            return "HEALTHY"
        if status == "DOWN":
            return "ERROR"
        return "DEGRADED"

    def _cache_has_fresh_quotes(self) -> bool:
        cache = getattr(self.context_engine, "cache", None)
        if cache is None:
            return False
        try:
            stale_after = float(self.settings.MARKET_POLL_INTERVAL) * float(
                self.settings.QUOTE_STALE_MULTIPLIER
            )
            quotes = cache.all_fresh(stale_after)
            return any(bool(item.get("is_fresh")) for item in quotes.values())
        except Exception:
            return False

    def _broker_clock(self) -> dict[str, Any]:
        try:
            return dict(self.context_engine.clock.describe())
        except Exception:
            return {}

    # ------------------------------------------------------------------
    # Per-symbol quality
    # ------------------------------------------------------------------
    def symbol_quality(
        self,
        symbol: str,
        timeframe: str | None = None,
        lookback: int | None = None,
        *,
        include_quote_checks: bool = True,
        include_candle_checks: bool = True,
        include_spread_checks: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Build a deterministic per-symbol quality report from bounded data."""
        current = float(now if now is not None else self._now())
        tf = normalize_timeframe(timeframe or str(param(self._params, "DQ_DEFAULT_TIMEFRAME")))
        wanted = int(lookback or int(param(self._params, "DQ_MAX_LOOKBACK")))
        maximum = int(param(self._params, "DQ_MAX_LOOKBACK"))
        if wanted <= 0 or wanted > maximum:
            wanted = maximum
        info = self.context_engine.resolve_symbol(symbol)
        quote = self.context_engine.quote_snapshot(info["symbol"], info=info, now_epoch=int(current))

        warnings: list[str] = []
        missing_data: list[str] = []
        critical: list[str] = []

        freshness = classify_freshness(quote, self._params, current)
        validation = validate_quote(quote, self._params, now_epoch=current)
        tracker_snapshot = self.tracker.snapshot(current)
        tracked = tracker_snapshot.get("symbols", {}).get(info["symbol"].upper(), {})

        series: list[dict[str, Any]] = []
        integrity: dict[str, Any] = {"included": False}
        gaps: dict[str, Any] = {"included": False}
        spread: dict[str, Any] = {"included": False}
        atr: float | None = None
        previous_mid: float | None = None

        if include_candle_checks:
            series = self.context_engine.series(info["symbol"], tf, wanted, info)
            integrity = analyze_candle_integrity(series, tf, self._params, current)
            gaps = detect_candle_gaps(series, tf, self._params, current)
            completed = analytics.completed_candles(series)
            closes = [finite_float(item.get("close")) for item in completed]
            closes = [value for value in closes if value is not None and value > 0]
            atr = analytics.atr(completed, int(param(self._params, "CONTEXT_ATR_PERIOD")))
            if len(closes) >= 2:
                previous_mid = closes[-2]
            if not series:
                missing_data.append("candles")
            if gaps.get("suspicious_gap_count", 0):
                warnings.append("suspicious_candle_gaps")
            if not integrity.get("integrity_valid", False) and series:
                critical.append("candle_integrity")

        # Re-run quote validation with jump context derived from candles.
        validation = validate_quote(
            quote,
            self._params,
            previous_mid=previous_mid,
            atr=atr,
            now_epoch=current,
        )

        if include_spread_checks:
            history_points: list[float] = []
            window = int(param(self._params, "DQ_SPREAD_WINDOW"))
            for candle in analytics.completed_candles(series)[-window:]:
                value = finite_float(candle.get("spread"))
                if value is not None:
                    history_points.append(value)
            spread = spread_reliability(quote, history_points, self._params)
            if str(spread.get("classification")) == "ABNORMAL":
                warnings.append("abnormal_spread")

        if not include_quote_checks:
            warnings.append("quote_checks_not_requested")

        quote_checks = validation.get("checks", {}) if include_quote_checks else {}
        integrity_checks = integrity.get("checks", {}) if include_candle_checks else {}
        checks: dict[str, bool] = {
            "mt5_connected": self._connected(),
            "quote_available": bool(include_quote_checks and quote.get("market_available")),
            "quote_fresh": bool(
                include_quote_checks and freshness.get("classification") == "FRESH"
            ),
            "quote_valid": bool(
                include_quote_checks
                and all(bool(value) for value in quote_checks.values())
            ),
            "candle_integrity": bool(
                include_candle_checks and integrity.get("integrity_valid", False)
            ),
            "candle_continuity": bool(
                include_candle_checks and gaps.get("checks", {}).get("continuous", False)
            ),
            "timestamp_valid": bool(
                quote_checks.get("timestamp_valid", False)
                and integrity_checks.get("timestamp_valid", False)
                if include_candle_checks
                else quote_checks.get("timestamp_valid", False)
            ),
            "spread_available": bool(
                include_spread_checks and spread.get("current_points") is not None
            ),
            "feed_activity": bool(tracked) and (
                finite_float(tracked.get("observation_age_seconds")) or 0.0
            ) <= float(param(self._params, "DQ_FROZEN_WINDOW_SECONDS")),
        }
        if not include_quote_checks:
            checks.pop("quote_available", None)
            checks.pop("quote_fresh", None)
            checks.pop("quote_valid", None)
        if not include_candle_checks:
            checks.pop("candle_integrity", None)
            checks.pop("candle_continuity", None)

        for code in ("invalid_bid", "invalid_ask", "invalid_timestamp", "crossed_market", "future_timestamp"):
            if any(item.get("code") == code for item in validation.get("issues", [])):
                critical.append(code)
        if freshness.get("classification") == "EXPIRED":
            critical.append("quote_expired")
        if not checks.get("mt5_connected", False):
            critical.append("mt5_connected")

        score = score_reliability(
            checks,
            self._params,
            critical_failures=critical,
            warnings=warnings,
            missing_data=missing_data,
        )
        payload = {
            "generated_at": iso_utc(current),
            "symbol": info["symbol"],
            "timeframe": tf,
            "lookback": wanted,
            "quote": quote,
            "freshness": freshness,
            "validation": validation,
            "candle_integrity": integrity,
            "candle_gaps": gaps,
            "spread": spread,
            "tracker": tracked,
            "quality": score,
            "warnings": score.get("warnings", []),
            "missing_data": missing_data,
            "disclaimer": score.get("disclaimer"),
            "meta": {
                "engine_version": "1.0.0",
                "request_id": get_request_id(),
                "method": "deterministic_rule_set_v1",
                "includes": {
                    "quote_checks": bool(include_quote_checks),
                    "candle_checks": bool(include_candle_checks),
                    "spread_checks": bool(include_spread_checks),
                },
            },
        }
        self._emit_symbol_events(info["symbol"], freshness, validation, gaps, score)
        return payload

    def _emit_symbol_events(
        self,
        symbol: str,
        freshness: Mapping[str, Any],
        validation: Mapping[str, Any],
        gaps: Mapping[str, Any],
        score: Mapping[str, Any],
    ) -> None:
        """Emit transition-only reliability events for per-symbol problems."""
        classification = str(freshness.get("classification") or UNKNOWN)
        if classification in {"STALE", "EXPIRED"}:
            self.tracker.record_issue(
                "quote_stale",
                "HIGH" if classification == "EXPIRED" else "MEDIUM",
                symbol=symbol,
                reason=f"Quote freshness is {classification}",
                details={
                    "broker_age_seconds": freshness.get("broker_age_seconds"),
                    "thresholds": freshness.get("thresholds", {}),
                },
            )
        elif classification == "FRESH":
            self.tracker.recover_issue("quote_stale", symbol=symbol, reason="Quote freshness recovered")
        for issue in validation.get("issues", []):
            code = str(issue.get("code") or "")
            if code in {"invalid_bid", "invalid_ask", "crossed_market", "future_timestamp", "price_jump"}:
                self.tracker.record_issue(
                    "quote_anomaly",
                    str(issue.get("severity") or "MEDIUM"),
                    symbol=symbol,
                    reason=str(issue.get("explanation") or code),
                    details=dict(issue),
                )
        if int(gaps.get("suspicious_gap_count", 0) or 0) > 0:
            self.tracker.record_issue(
                "candle_gap",
                str(gaps.get("maximum_severity") or "MEDIUM"),
                symbol=symbol,
                reason="Suspicious candle gaps detected in the requested series",
                details={"gap_count": gaps.get("gap_count"), "maximum_severity": gaps.get("maximum_severity")},
            )
        self.flush_events()

    # ------------------------------------------------------------------
    # Event query
    # ------------------------------------------------------------------
    def reliability_events(
        self,
        limit: int | None = None,
        *,
        symbol: str | None = None,
        severity: str | None = None,
        event_type: str | None = None,
        status: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return sanitized reliability events from existing ServiceEvent rows."""
        maximum = int(param(self._params, "DQ_MAX_EVENT_QUERY_LIMIT"))
        wanted = int(limit or 50)
        wanted = max(1, min(wanted, maximum))
        # Ensure queued transitions are visible before querying.
        self.flush_events()
        fetch = min(maximum, max(wanted * 5, wanted))
        rows = recent_events(self.session_factory, limit=fetch, kind="reliability")
        filtered: list[dict[str, Any]] = []

        def in_range(timestamp: str) -> bool:
            epoch = _parse_iso(timestamp)
            if start is not None:
                start_epoch = _parse_iso(start)
                if start_epoch is not None and (epoch is None or epoch < start_epoch):
                    return False
            if end is not None:
                end_epoch = _parse_iso(end)
                if end_epoch is not None and (epoch is None or epoch > end_epoch):
                    return False
            return True

        for row in rows:
            details = dict(row.get("details") or {})
            if symbol and str(details.get("symbol") or "").upper() != symbol.strip().upper():
                continue
            if severity and str(details.get("severity") or "").upper() != severity.strip().upper():
                continue
            if event_type and str(details.get("event_type") or "") != event_type.strip():
                continue
            if status and str(details.get("status") or "").upper() != status.strip().upper():
                continue
            if not in_range(str(row.get("timestamp") or "")):
                continue
            filtered.append(
                {
                    "timestamp": row.get("timestamp"),
                    "level": row.get("level"),
                    "event_id": details.get("event_id"),
                    "event_type": details.get("event_type"),
                    "severity": details.get("severity"),
                    "symbol": details.get("symbol"),
                    "timeframe": details.get("timeframe"),
                    "status": details.get("status"),
                    "reason": row.get("message"),
                    "details": details.get("details", {}),
                    "recovery": details.get("recovery"),
                    "request_id": details.get("request_id"),
                }
            )
            if len(filtered) >= wanted:
                break
        return filtered

    def reliability_summary(self) -> dict[str, Any]:
        """Lightweight additive summary for authenticated diagnostics."""
        snapshot = self.tracker.snapshot(self._now())
        frozen = self.tracker.detect_frozen(self._now())
        return {
            "tracked_symbols": snapshot.get("tracked_symbols", 0),
            "connection_recovery": snapshot.get("connection", {}).get("recovery_state"),
            "collector_polls": snapshot.get("collector", {}).get("polls", 0),
            "open_issues": len(snapshot.get("open_issues", [])),
            "frozen_status": frozen.get("status"),
            "quality_score": score_reliability(
                {
                    "mt5_connected": self._connected(),
                    "feed_activity": frozen.get("status") != "FROZEN",
                    "quote_available": bool(snapshot.get("tracked_symbols", 0) > 0),
                },
                self._params,
            )["score"],
        }


def _parse_iso(value: str) -> float | None:
    if not value:
        return None
    text = value.strip()
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()
