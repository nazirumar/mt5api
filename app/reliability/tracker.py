"""Bounded in-memory feed observation state and issue lifecycle tracking."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from ..mt5.timeframes import normalize_timeframe
from .candles import analyze_candle_integrity, detect_candle_gaps
from .common import (
    finite_float,
    in_hour_window,
    iso_utc,
    param,
    parse_epoch,
    parse_hour_windows,
)


@dataclass
class Issue:
    event_type: str
    severity: str
    symbol: str | None
    timeframe: str | None
    first_seen: float
    last_seen: float
    reason: str
    details: dict[str, Any] = field(default_factory=dict)
    recovered_at: float | None = None

    @property
    def status(self) -> str:
        return "RECOVERED" if self.recovered_at is not None else "OPEN"

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["status"] = self.status
        result["detected_at"] = iso_utc(self.first_seen)
        result["last_seen"] = iso_utc(self.last_seen)
        result["recovery_detected_at"] = iso_utc(self.recovered_at)
        result["duration_seconds"] = round((self.recovered_at or self.last_seen) - self.first_seen, 3)
        return result


class ReliabilityTracker:
    """Thread-safe, bounded observation history derived from existing polls."""

    def __init__(self, params: Mapping[str, Any] | None = None):
        self.params = dict(params or {})
        self._lock = threading.RLock()
        self._observations: dict[str, deque[dict[str, Any]]] = {}
        self._spreads: dict[str, deque[float]] = {}
        self._last_change: dict[str, float] = {}
        self._candle_epochs: dict[tuple[str, str], deque[int]] = {}
        self._issues: dict[tuple[str, str, str], Issue] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=500)
        self._cooldowns: dict[tuple[str, str, str], float] = {}
        self._connection: dict[str, Any] = {
            "initialized": False,
            "connected": False,
            "last_connect": None,
            "last_disconnect": None,
            "last_reconnect_attempt": None,
            "reconnect_attempts": 0,
            "uptime_started": None,
            "interruptions": 0,
            "consecutive_failures": 0,
            "recovery_state": "UNKNOWN",
        }
        self._collector: dict[str, Any] = {
            "polls": 0,
            "successes": 0,
            "failures": 0,
            "consecutive_failures": 0,
            "last_poll_at": None,
            "last_error": None,
        }

    def _now(self, value: float | None) -> float:
        return float(value if value is not None else time.time())

    def _prune_symbol(self, symbol: str) -> None:
        maximum = int(param(self.params, "DQ_MAX_TRACKED_SYMBOLS"))
        if symbol in self._observations or len(self._observations) < maximum:
            return
        oldest = min(self._observations, key=lambda key: self._observations[key][-1]["observed_at"])
        self._observations.pop(oldest, None)
        self._spreads.pop(oldest, None)
        self._last_change.pop(oldest, None)

    @staticmethod
    def _spread_points(quote: Mapping[str, Any]) -> float | None:
        points = finite_float(quote.get("spread_points"))
        if points is not None:
            return points
        spread = finite_float(quote.get("spread"))
        price = finite_float(quote.get("point"))
        return spread / price if spread is not None and price not in (None, 0.0) else None

    def record_quote(
        self, symbol: str, quote: Mapping[str, Any], now: float | None = None
    ) -> dict[str, Any]:
        current = self._now(now)
        name = str(symbol or quote.get("symbol") or "").strip().upper()
        bid = finite_float(quote.get("bid"))
        ask = finite_float(quote.get("ask"))
        mid = None if bid is None or ask is None else (bid + ask) / 2.0
        broker_epoch = parse_epoch(quote.get("timestamp"))
        points = self._spread_points(quote)
        with self._lock:
            self._prune_symbol(name)
            history = self._observations.setdefault(
                name, deque(maxlen=int(param(self.params, "DQ_MAX_OBSERVATIONS_PER_SYMBOL")))
            )
            previous = history[-1] if history else None
            changed = bool(
                previous is None
                or previous.get("bid") != bid
                or previous.get("ask") != ask
                or (
                    previous.get("broker_epoch") is not None
                    and broker_epoch is not None
                    and broker_epoch > previous["broker_epoch"]
                )
            )
            if changed:
                self._last_change[name] = current
            seconds_since_change = 0.0 if changed else current - self._last_change.get(name, current)
            observation = {
                "observed_at": current,
                "broker_epoch": broker_epoch,
                "bid": bid,
                "ask": ask,
                "mid": mid,
                "spread_points": points,
                "changed": changed,
                "status": str(quote.get("status") or "ok").lower(),
            }
            history.append(observation)
            if points is not None:
                spreads = self._spreads.setdefault(
                    name, deque(maxlen=int(param(self.params, "DQ_SPREAD_WINDOW")))
                )
                spreads.append(points)
            return {
                "symbol": name,
                "observed_at": iso_utc(current),
                "broker_timestamp": quote.get("timestamp"),
                "changed": changed,
                "seconds_since_value_change": round(seconds_since_change, 3),
                "observation_count": len(history),
                "spread_points": points,
            }

    def record_candle(
        self, symbol: str, timeframe: str, candle: Mapping[str, Any], now: float | None = None
    ) -> dict[str, Any]:
        current = self._now(now)
        tf = normalize_timeframe(timeframe)
        key = (str(symbol or "").strip().upper(), tf)
        epoch_value = parse_epoch(candle.get("epoch", candle.get("time")))
        epoch = int(epoch_value) if epoch_value is not None else None
        integrity = analyze_candle_integrity([candle], tf, self.params, current)
        with self._lock:
            history = self._candle_epochs.setdefault(key, deque(maxlen=200))
            previous = history[-1] if history else None
            gaps = {"gaps": [], "gap_count": 0, "suspicious_gap_count": 0, "checks": {}, "maximum_severity": "NONE"}
            if previous is not None and epoch is not None:
                gaps = detect_candle_gaps(
                    [{"epoch": previous}, {"epoch": epoch}], tf, self.params, current
                )
            regressed = bool(previous is not None and epoch is not None and epoch <= previous)
            if epoch is not None and (previous is None or epoch > previous):
                history.append(epoch)
        return {
            "symbol": key[0],
            "timeframe": tf,
            "epoch": epoch,
            "previous_epoch": previous,
            "regressed": regressed,
            "integrity": integrity,
            "gaps": gaps,
        }

    def record_connection(
        self, connected: bool, message: str | None = None, now: float | None = None
    ) -> dict[str, Any] | None:
        current = self._now(now)
        with self._lock:
            previous = self._connection["connected"]
            self._connection["connected"] = bool(connected)
            if previous == connected:
                return None
            event: dict[str, Any] | None = None
            if connected:
                self._connection["last_connect"] = current
                self._connection["uptime_started"] = current
                self._connection["consecutive_failures"] = 0
                self._connection["recovery_state"] = "RECOVERED"
                if previous is not None:
                    event = self.record_issue(
                        "mt5_reconnected", "INFO", reason=message or "MT5 terminal reconnected",
                        details={"connected_at": iso_utc(current)}, now=current,
                    )
                    self.recover_issue(
                        "mt5_disconnected", reason="MT5 terminal connection restored", now=current
                    )
            else:
                self._connection["last_disconnect"] = current
                self._connection["uptime_started"] = None
                self._connection["interruptions"] += 1
                self._connection["recovery_state"] = "DEGRADED"
                event = self.record_issue(
                    "mt5_disconnected", "HIGH", reason=message or "MT5 terminal disconnected",
                    details={"disconnected_at": iso_utc(current)}, now=current,
                )
            return event

    def record_reconnect_attempt(self, now: float | None = None) -> None:
        current = self._now(now)
        with self._lock:
            self._connection["reconnect_attempts"] += 1
            self._connection["last_reconnect_attempt"] = current
            self._connection["recovery_state"] = "RECONNECTING"

    def record_collector_poll(
        self, success: bool, error: str | None = None, now: float | None = None
    ) -> None:
        current = self._now(now)
        with self._lock:
            self._collector["polls"] += 1
            self._collector["last_poll_at"] = current
            self._collector["last_error"] = error
            if success:
                self._collector["successes"] += 1
                self._collector["consecutive_failures"] = 0
            else:
                self._collector["failures"] += 1
                self._collector["consecutive_failures"] += 1

    def record_issue(
        self,
        event_type: str,
        severity: str,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        reason: str = "",
        details: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        current = self._now(now)
        key = (event_type, str(symbol or ""), str(timeframe or ""))
        with self._lock:
            existing = self._issues.get(key)
            if existing and existing.status == "OPEN":
                existing.last_seen = current
                existing.severity = severity
                last_emitted = self._cooldowns.get(key, existing.first_seen)
                if current - last_emitted < float(param(self.params, "DQ_EVENT_COOLDOWN_SECONDS")):
                    return None
            elif existing and existing.status == "RECOVERED":
                self._issues.pop(key, None)
                existing = None
            if existing is None:
                existing = Issue(
                    event_type=event_type,
                    severity=severity,
                    symbol=symbol or None,
                    timeframe=timeframe or None,
                    first_seen=current,
                    last_seen=current,
                    reason=reason,
                    details=dict(details or {}),
                )
                self._issues[key] = existing
            self._cooldowns[key] = current
            event = {
                "event_id": uuid.uuid4().hex,
                "event_type": event_type,
                "severity": severity,
                "symbol": symbol or None,
                "timeframe": timeframe or None,
                "status": "OPEN",
                "detected_at": iso_utc(existing.first_seen),
                "reason": reason,
                "details": dict(details or {}),
                "recovery": None,
            }
            self._events.append(event)
            return event

    def recover_issue(
        self,
        event_type: str,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        current = self._now(now)
        key = (event_type, str(symbol or ""), str(timeframe or ""))
        with self._lock:
            issue = self._issues.get(key)
            if issue is None or issue.status == "RECOVERED":
                return None
            issue.recovered_at = current
            issue.last_seen = current
            event = {
                "event_id": uuid.uuid4().hex,
                "event_type": event_type,
                "severity": "INFO",
                "symbol": symbol or None,
                "timeframe": timeframe or None,
                "status": "RECOVERED",
                "detected_at": iso_utc(issue.first_seen),
                "reason": reason or "Reliability issue recovered",
                "details": {
                    "recovery_duration_seconds": round(current - issue.first_seen, 3),
                    "recovery_detected_at": iso_utc(current),
                },
                "recovery": {
                    "failure_detected_at": iso_utc(issue.first_seen),
                    "recovery_detected_at": iso_utc(current),
                    "recovery_duration_seconds": round(current - issue.first_seen, 3),
                    "status": "RECOVERED",
                    "notes": reason,
                },
            }
            self._events.append(event)
            return event

    def detect_frozen(self, now: float | None = None) -> dict[str, Any]:
        current = self._now(now)
        window = float(param(self.params, "DQ_FROZEN_WINDOW_SECONDS"))
        min_observations = int(param(self.params, "DQ_FROZEN_MIN_OBSERVATIONS"))
        ratio = float(param(self.params, "DQ_FROZEN_ALL_SYMBOLS_RATIO"))
        with self._lock:
            summaries = []
            for symbol, history in self._observations.items():
                if not history:
                    continue
                latest = history[-1]
                age = max(0.0, current - latest["observed_at"])
                summaries.append(
                    {
                        "symbol": symbol,
                        "observation_age_seconds": round(age, 3),
                        "broker_timestamp": iso_utc(latest.get("broker_epoch")),
                        "seconds_since_value_change": round(
                            0.0 if latest.get("changed") else current - self._last_change.get(symbol, current), 3
                        ),
                    }
                )
            disconnected = not bool(self._connection["connected"]) and self._connection["last_connect"] is not None
            collector_stalled = self._collector["consecutive_failures"] >= min_observations
        total = len(summaries)
        if total < min_observations:
            return {
                "status": "UNKNOWN", "reason": "Insufficient observations", "affected_symbols": [],
                "duration_seconds": None, "symbols_observed": total, "detected_at": iso_utc(current),
            }
        active = [item for item in summaries if item["observation_age_seconds"] <= window]
        affected = [item["symbol"] for item in summaries if item["observation_age_seconds"] > window]
        windows = parse_hour_windows((self.params or {}).get("active_utc_windows") or param(self.params, "DQ_ACTIVE_UTC_WINDOWS"))
        # Frozen detection applies only while activity is expected; outside the
        # configured active windows the feed is considered quiet, not frozen.
        quiet = not in_hour_window(datetime.fromtimestamp(current, timezone.utc), windows)
        if quiet and not disconnected and not collector_stalled:
            return {
                "status": "NOT_FROZEN", "reason": "Quiet UTC window; widened freshness rules apply",
                "affected_symbols": affected, "duration_seconds": None,
                "symbols_observed": total, "detected_at": iso_utc(current),
            }
        # The ratio is the minimum share of symbols that must still be active;
        # a strict comparison keeps the all-active case healthy even if the
        # configured ratio is 1.0.
        frozen = disconnected or collector_stalled or not active or len(active) / total < ratio
        if not frozen:
            return {
                "status": "NOT_FROZEN", "reason": "Quote observations are advancing",
                "affected_symbols": affected, "duration_seconds": None,
                "symbols_observed": total, "detected_at": iso_utc(current),
            }
        reasons = []
        if disconnected:
            reasons.append("MT5 disconnected while cached quotes remain")
        if collector_stalled:
            reasons.append("collector failures exceeded the detection threshold")
        if not active:
            reasons.append("no symbol observation advanced within the detection window")
        elif len(active) / total < ratio:
            reasons.append("most monitored symbols stopped updating")
        newest = max((item["observation_age_seconds"] for item in summaries), default=0.0)
        return {
            "status": "FROZEN",
            "reason": "; ".join(reasons),
            "affected_symbols": affected,
            "duration_seconds": round(max(0.0, newest - window), 3),
            "symbols_observed": total,
            "active_symbols": len(active),
            "detected_at": iso_utc(current),
        }

    def evaluate_frozen(self, now: float | None = None) -> dict[str, Any]:
        result = self.detect_frozen(now)
        if result["status"] == "FROZEN":
            self.record_issue(
                "feed_stalled", "HIGH", reason=str(result["reason"]),
                details={key: value for key, value in result.items() if key != "status"},
                now=now,
            )
        elif result["status"] in {"NOT_FROZEN", "UNKNOWN"}:
            self.recover_issue("feed_stalled", reason="Feed observations resumed", now=now)
        return result

    def drain_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            count = len(self._events) if limit is None else max(0, min(int(limit), len(self._events)))
            return [self._events.popleft() for _ in range(count)]

    def has_events(self) -> bool:
        with self._lock:
            return bool(self._events)

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        current = self._now(now)
        with self._lock:
            connection = dict(self._connection)
            connection["uptime_seconds"] = (
                round(current - connection["uptime_started"], 3)
                if connection["uptime_started"] is not None else None
            )
            collector = dict(self._collector)
            collector["last_poll_at"] = iso_utc(collector["last_poll_at"])
            symbols: dict[str, Any] = {}
            for symbol, history in self._observations.items():
                if not history:
                    continue
                latest = history[-1]
                spreads = list(self._spreads.get(symbol, []))
                symbols[symbol] = {
                    "observations": len(history),
                    "last_observed_at": iso_utc(latest["observed_at"]),
                    "observation_age_seconds": round(max(0.0, current - latest["observed_at"]), 3),
                    "last_broker_timestamp": iso_utc(latest.get("broker_epoch")),
                    "last_value_change_at": iso_utc(self._last_change.get(symbol)),
                    "seconds_since_value_change": round(
                        0.0 if latest.get("changed") else current - self._last_change.get(symbol, current), 3
                    ),
                    "spread_points": spreads[-1] if spreads else None,
                }
            issues = [issue.to_dict() for issue in self._issues.values()]
            return {
                "connection": connection,
                "collector": collector,
                "symbols": symbols,
                "open_issues": [item for item in issues if item["status"] == "OPEN"],
                "issues": issues,
                "tracked_symbols": len(symbols),
                "tracked_candle_pairs": len(self._candle_epochs),
                "max_observations_per_symbol": int(param(self.params, "DQ_MAX_OBSERVATIONS_PER_SYMBOL")),
            }
