"""Phase 23 alert evaluation engine.

Event-driven, read-only, no MT5 polling, no trading. Integrates with the existing
MarketCollector quote/candle flow and reliability/feed transitions.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from ..core.logging import get_logger
from ..mt5.timeframes import normalize_timeframe
from .conditions import evaluate_candle_alert, evaluate_indicator_alert, evaluate_price_alert, evaluate_spread_alert
from .repository import AlertRepository
from .telegram import TelegramClient

logger = get_logger("nazbeen_mt5.alerts.engine")

PRICE_TYPES = {"price_above", "price_below", "price_crossing", "price_approaching"}
SPREAD_TYPES = {"spread_above", "spread_spike"}
CANDLE_TYPES = {"candle_close", "candle_body_size", "candle_range", "candle_direction"}
INDICATOR_TYPES = {"ema_crossover", "atr_threshold"}
FEED_TYPES = {"data_stale", "data_recovered", "symbol_unavailable", "quality_degraded"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    value = dt or _utc_now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class AlertEngine:
    def __init__(
        self,
        settings: Any,
        session_factory: Any,
        *,
        symbol_service: Any = None,
        subscriptions: Any = None,
        history: Any = None,
        candle_cache: Any = None,
    ):
        self.settings = settings
        self.session_factory = session_factory
        self.repository = AlertRepository(session_factory)
        self.symbol_service = symbol_service
        self.subscriptions = subscriptions
        self.history = history
        self.candle_cache = candle_cache
        self.telegram = TelegramClient(settings)
        from .dispatcher import NotificationDispatcher

        self.dispatcher = NotificationDispatcher(settings, self.repository, self.telegram, subscriptions=subscriptions)

        self._alerts: dict[str, dict[str, Any]] = {}
        self._by_symbol: dict[str, set[str]] = {}
        self._by_symbol_tf: dict[tuple[str, str], set[str]] = {}
        self._feed_alerts: set[str] = set()
        self._lock = asyncio.Lock()
        self._started = False
        self._last_eval_at: str | None = None
        self._eval_count = 0
        self._trigger_count = 0
        self._dedupe_recent: deque[str] = deque(maxlen=5000)
        self._dedupe_set: set[str] = set()
        self._last_feed_state: dict[str, dict[str, Any]] = {}

    @property
    def running(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        await self.reload()
        if not bool(getattr(self.settings, "DISABLE_BACKGROUND", False)):
            await self.dispatcher.start()
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        await self.dispatcher.stop()
        self._started = False

    async def reload(self) -> None:
        rows = await asyncio.to_thread(self.repository.list_alerts, limit=5000)
        alerts = {str(row["id"]): row for row in rows}
        by_symbol: dict[str, set[str]] = {}
        by_symbol_tf: dict[tuple[str, str], set[str]] = {}
        feed_alerts: set[str] = set()
        for alert_id, alert in alerts.items():
            symbol = str(alert.get("symbol") or "").upper()
            tf = str(alert.get("timeframe") or "").upper()
            by_symbol.setdefault(symbol, set()).add(alert_id)
            if tf:
                by_symbol_tf.setdefault((symbol, tf), set()).add(alert_id)
            if str(alert.get("alert_type")) in FEED_TYPES:
                feed_alerts.add(alert_id)
        async with self._lock:
            self._alerts = alerts
            self._by_symbol = by_symbol
            self._by_symbol_tf = by_symbol_tf
            self._feed_alerts = feed_alerts

    def health(self) -> dict[str, Any]:
        summary = self.repository.summarize()
        return {
            "engine": {
                "running": self._started,
                "evaluation_enabled": bool(getattr(self.settings, "ALERTS_EVALUATION_ENABLED", True)),
                "last_evaluation_at": self._last_eval_at,
                "evaluations": self._eval_count,
                "triggers": self._trigger_count,
                "loaded_alerts": len(self._alerts),
            },
            "alerts": summary,
            "events": {"total": summary.get("events", 0)},
            "notifications": {
                "deliveries": summary.get("deliveries", 0),
                "failed": summary.get("failed_deliveries", 0),
                "dispatcher": self.dispatcher.stats(),
            },
            "telegram": self.telegram.status(),
        }

    async def on_quotes(self, quotes: list[dict[str, Any]], polled_at: float | None = None) -> None:
        if not self._enabled():
            return
        now = _utc_now()
        self._last_eval_at = _iso(now)
        self._eval_count += 1
        expired_ids: set[str] = set()
        for quote in quotes or []:
            symbol = str(quote.get("symbol") or "").upper()
            if not symbol:
                continue
            async with self._lock:
                alert_ids = list(self._by_symbol.get(symbol, set()))
            for alert_id in alert_ids:
                alert = self._alerts.get(alert_id)
                if not alert or not self._is_active(alert, now):
                    if alert and alert.get("_expired"):
                        expired_ids.add(alert_id)
                    continue
                atype = str(alert.get("alert_type"))
                if atype in PRICE_TYPES:
                    result = evaluate_price_alert(alert, quote, dict(alert.get("runtime_state") or {}))
                elif atype in SPREAD_TYPES:
                    result = evaluate_spread_alert(alert, quote, dict(alert.get("runtime_state") or {}))
                elif atype in FEED_TYPES:
                    result = self._evaluate_feed_quote_alert(alert, quote, now)
                else:
                    result = None
                if result is not None:
                    await self._apply_result(alert, result, now, quote=quote)
        for alert_id in expired_ids:
            await self._expire_alert(alert_id)

    async def on_candle(self, symbol: str, timeframe: str, candle: dict[str, Any]) -> None:
        if not self._enabled():
            return
        now = _utc_now()
        symbol_u = str(symbol or "").upper()
        tf = normalize_timeframe(timeframe)
        async with self._lock:
            alert_ids = list(self._by_symbol_tf.get((symbol_u, tf), set()))
        for alert_id in alert_ids:
            alert = self._alerts.get(alert_id)
            if not alert or not self._is_active(alert, now):
                continue
            atype = str(alert.get("alert_type"))
            if atype in CANDLE_TYPES:
                enriched = dict(candle)
                enriched["point"] = self._symbol_point(symbol_u)
                result = evaluate_candle_alert(alert, enriched, dict(alert.get("runtime_state") or {}))
            elif atype in INDICATOR_TYPES:
                candles = await self._recent_candles(symbol_u, tf)
                result = evaluate_indicator_alert(alert, candles, dict(alert.get("runtime_state") or {}))
            else:
                result = None
            if result is not None:
                await self._apply_result(alert, result, now, candle=candle)

    async def on_feed_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if not self._enabled():
            return
        now = _utc_now()
        symbol = str(payload.get("symbol") or "").upper()
        key = symbol or "__global__"
        self._last_feed_state[key] = {"event_type": event_type, "payload": dict(payload), "at": _iso(now)}
        async with self._lock:
            alert_ids = list(self._feed_alerts)
        for alert_id in alert_ids:
            alert = self._alerts.get(alert_id)
            if not alert or not self._is_active(alert, now):
                continue
            alert_symbol = str(alert.get("symbol") or "").upper()
            if alert_symbol and symbol and alert_symbol != symbol:
                continue
            result = self._evaluate_feed_transition_alert(alert, event_type, payload, now)
            if result is not None:
                await self._apply_result(alert, result, now)

    def _enabled(self) -> bool:
        return bool(getattr(self.settings, "ALERTS_ENABLED", True)) and bool(
            getattr(self.settings, "ALERTS_EVALUATION_ENABLED", True)
        )

    def _is_active(self, alert: dict[str, Any], now: datetime) -> bool:
        if not bool(alert.get("enabled", False)):
            return False
        if str(alert.get("status")) != "ACTIVE":
            return False
        expires = alert.get("expires_at")
        if expires:
            try:
                exp = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= now:
                    alert["_expired"] = True
                    return False
            except Exception:
                pass
        return True

    async def _expire_alert(self, alert_id: str) -> None:
        await asyncio.to_thread(self.repository.update_alert, alert_id, {"status": "EXPIRED", "enabled": False})
        await self.reload()

    def _symbol_point(self, symbol: str) -> float:
        try:
            if self.symbol_service is not None:
                info = self.symbol_service.get_symbol(symbol)
                point = float(info.get("point") or 0)
                if point > 0:
                    return point
        except Exception:
            pass
        return 1.0

    async def _recent_candles(self, symbol: str, timeframe: str) -> list[dict[str, Any]]:
        # Prefer candle cache/history; never fabricate.
        try:
            if self.candle_cache is not None and hasattr(self.candle_cache, "get_many"):
                cached = self.candle_cache.get_many([(symbol, timeframe)])
                # cache may return latest only; fall through to history.
                if isinstance(cached, list) and len(cached) >= 30:
                    return cached
        except Exception:
            pass
        try:
            if self.history is not None and hasattr(self.history, "get_recent_candles"):
                rows = await asyncio.to_thread(self.history.get_recent_candles, symbol, timeframe, 120)
                if rows:
                    return rows
        except Exception:
            pass
        try:
            if self.history is not None and hasattr(self.history, "repository"):
                rows = await asyncio.to_thread(self.history.repository.get_candles, symbol, timeframe, limit=120)
                if rows:
                    return rows
        except Exception:
            pass
        return []

    def _evaluate_feed_quote_alert(self, alert: dict[str, Any], quote: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        atype = str(alert.get("alert_type"))
        cond = dict(alert.get("condition") or {})
        state = dict(alert.get("runtime_state") or {})
        symbol = str(alert.get("symbol") or "").upper()
        status = str(quote.get("status") or "").lower()
        market_available = bool(quote.get("market_available", True))

        if atype == "data_stale":
            stale_seconds = float(cond.get("stale_seconds") or 0)
            age = quote.get("age_seconds")
            try:
                age_f = float(age) if age is not None else None
            except Exception:
                age_f = None
            is_stale = bool(status in {"stale", "expired"} or (age_f is not None and age_f >= stale_seconds))
            was = bool(state.get("active"))
            state["active"] = is_stale
            if is_stale and not was:
                return {"triggered": True, "state": state, "payload": {"reason": "Market data stale", "observed": age_f, "target": stale_seconds}}
            if (not is_stale) and was:
                # recovery is a separate alert type; just clear state.
                state["recovered_at"] = _iso(now)
            return {"triggered": False, "state": state}

        if atype == "data_recovered":
            age = quote.get("age_seconds")
            try:
                age_f = float(age) if age is not None else None
            except Exception:
                age_f = None
            is_ok = status == "ok" and (age_f is None or age_f < float(cond.get("stale_seconds") or 30))
            was_ok = bool(state.get("ok"))
            state["ok"] = is_ok
            if is_ok and not was_ok and state.get("seen_bad"):
                state["seen_bad"] = False
                return {"triggered": True, "state": state, "payload": {"reason": "Market data recovered", "observed": age_f}}
            if not is_ok:
                state["seen_bad"] = True
            return {"triggered": False, "state": state}

        if atype == "symbol_unavailable":
            unavailable = (not market_available) or status in {"not_found", "unavailable", "no_data"}
            was = bool(state.get("active"))
            state["active"] = unavailable
            since = state.get("since")
            if unavailable and not was:
                state["since"] = time.time()
            if unavailable:
                since_f = float(state.get("since") or time.time())
                elapsed = time.time() - since_f
                needed = float(cond.get("unavailable_seconds") or 60)
                if elapsed >= needed and not bool(state.get("fired")):
                    state["fired"] = True
                    return {"triggered": True, "state": state, "payload": {"reason": "Symbol unavailable", "observed": elapsed, "target": needed}}
            else:
                state["since"] = None
                state["fired"] = False
            return {"triggered": False, "state": state}

        if atype == "quality_degraded":
            # Uses quote quality fields when present; otherwise no fabrication.
            quality = quote.get("quality_score")
            try:
                qf = float(quality) if quality is not None else None
            except Exception:
                qf = None
            if qf is None:
                return {"triggered": False, "state": state}
            threshold = float(cond.get("quality_below") or 60)
            active = qf < threshold
            was = bool(state.get("active"))
            state["active"] = active
            if active and not was:
                return {"triggered": True, "state": state, "payload": {"reason": "Feed quality degraded", "observed": qf, "target": threshold}}
            return {"triggered": False, "state": state}

        return None

    def _evaluate_feed_transition_alert(self, alert: dict[str, Any], event_type: str, payload: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        atype = str(alert.get("alert_type"))
        state = dict(alert.get("runtime_state") or {})
        # Minimal transition-based handling; quote path handles most feed alerts.
        if atype == "data_recovered" and event_type in {"data_recovered", "feed_recovered"}:
            if not bool(state.get("fired_for", "")) == event_type:
                state["fired_for"] = event_type
                return {"triggered": True, "state": state, "payload": {"reason": "Feed recovered", "observed": payload}}
        return {"triggered": False, "state": state}

    async def _apply_result(self, alert: dict[str, Any], result: dict[str, Any], now: datetime, quote: dict[str, Any] | None = None, candle: dict[str, Any] | None = None) -> None:
        state = dict(result.get("state") or {})
        alert_id = str(alert["id"])
        await asyncio.to_thread(
            self.repository.update_alert,
            alert_id,
            {"last_evaluated_at": now, "runtime_state": state},
        )
        alert["runtime_state"] = state
        alert["last_evaluated_at"] = _iso(now)

        if not result.get("triggered"):
            return

        cooldown = int(alert.get("cooldown_seconds") or 0)
        last_triggered = alert.get("last_triggered_at")
        if cooldown > 0 and last_triggered:
            try:
                lt = datetime.fromisoformat(str(last_triggered).replace("Z", "+00:00"))
                if lt.tzinfo is None:
                    lt = lt.replace(tzinfo=timezone.utc)
                if (now - lt).total_seconds() < cooldown:
                    return
            except Exception:
                pass

        payload = dict(result.get("payload") or {})
        payload.setdefault("alert_name", alert.get("name"))
        payload.setdefault("symbol", alert.get("symbol"))
        payload.setdefault("timeframe", alert.get("timeframe"))
        payload.setdefault("alert_type", alert.get("alert_type"))
        payload.setdefault("triggered_at", _iso(now))
        if quote is not None:
            for key in ("bid", "ask", "mid", "last", "spread_points", "age_seconds", "status", "timestamp"):
                if key in quote and key not in payload:
                    payload[key] = quote.get(key)
        if candle is not None:
            for key in ("epoch", "time", "open", "high", "low", "close"):
                if key in candle and key not in payload:
                    payload[f"candle_{key}"] = candle.get(key)

        dedupe_key = self._dedupe_key(alert, payload)
        if not self._remember_dedupe(dedupe_key):
            return

        event = await asyncio.to_thread(
            self.repository.create_event,
            {
                "alert_id": alert_id,
                "client_id": alert.get("client_id"),
                "event_type": "alert.triggered",
                "symbol": alert.get("symbol"),
                "timeframe": alert.get("timeframe"),
                "severity": self._severity(alert),
                "triggered_at": now,
                "dedupe_key": dedupe_key,
                "payload": payload,
                "delivery_status": "PENDING",
            },
        )
        if event is None:
            return

        self._trigger_count += 1
        update: dict[str, Any] = {
            "last_triggered_at": now,
            "last_triggered_value": payload.get("observed") if isinstance(payload.get("observed"), dict) else {"value": payload.get("observed")},
        }
        # One-shot alerts: disable after trigger; repeating alerts remain active.
        cooldown_or_repeating = cooldown > 0 or bool(alert.get("repeating", False))
        one_shot = bool(alert.get("one_shot", True)) and not cooldown_or_repeating
        if one_shot and str(alert.get("alert_type")) in PRICE_TYPES | SPREAD_TYPES | CANDLE_TYPES | INDICATOR_TYPES | FEED_TYPES:
            # Default one-shot unless cooldown configured; user can re-enable.
            if int(alert.get("cooldown_seconds") or 0) == 0:
                update["enabled"] = False
                update["status"] = "TRIGGERED"
        await asyncio.to_thread(self.repository.update_alert, alert_id, update)
        await self.reload()

        channels = list(alert.get("notification_channels") or ["telegram", "internal"])
        if self.dispatcher._queue is None and not bool(getattr(self.settings, "DISABLE_BACKGROUND", False)):
            # should not happen when started, but keep safe
            await self.dispatcher.start()
        await self.dispatcher.enqueue_event(event, channels)
        self._publish_alert_event("alert.triggered", alert, event)

    def _severity(self, alert: dict[str, Any]) -> str:
        atype = str(alert.get("alert_type"))
        if atype in {"symbol_unavailable", "quality_degraded", "data_stale"}:
            return "WARNING"
        return "INFO"

    def _dedupe_key(self, alert: dict[str, Any], payload: dict[str, Any]) -> str:
        alert_id = alert.get("id")
        atype = alert.get("alert_type")
        epoch = payload.get("epoch") or payload.get("candle_epoch")
        target = payload.get("target")
        observed = payload.get("observed")
        side = (alert.get("runtime_state") or {}).get("side")
        active = (alert.get("runtime_state") or {}).get("active")
        bucket = None
        if epoch is not None:
            bucket = f"epoch:{epoch}"
        elif atype in PRICE_TYPES:
            bucket = f"side:{side}:target:{target}"
        elif atype in SPREAD_TYPES | FEED_TYPES:
            bucket = f"active:{active}"
        else:
            bucket = f"obs:{observed}"
        return f"alert:{alert_id}:{atype}:{bucket}"[:160]

    def _remember_dedupe(self, key: str) -> bool:
        if key in self._dedupe_set:
            return False
        self._dedupe_recent.append(key)
        self._dedupe_set.add(key)
        while len(self._dedupe_set) > self._dedupe_recent.maxlen:
            old = self._dedupe_recent.popleft()
            self._dedupe_set.discard(old)
        return True

    def _publish_alert_event(self, event_type: str, alert: dict[str, Any], event: dict[str, Any]) -> None:
        if self.subscriptions is None:
            return
        publisher = getattr(self.subscriptions, "publish_alert_event", None) or getattr(self.subscriptions, "publish_all", None)
        if not publisher:
            return
        try:
            publisher(
                {
                    "type": event_type,
                    "data": {
                        "event_id": event.get("id"),
                        "alert_id": alert.get("id"),
                        "alert_name": alert.get("name"),
                        "symbol": alert.get("symbol"),
                        "timeframe": alert.get("timeframe"),
                        "alert_type": alert.get("alert_type"),
                        "severity": event.get("severity"),
                        "triggered_at": event.get("triggered_at"),
                        "payload": event.get("payload", {}),
                    },
                }
            )
        except Exception:
            pass
