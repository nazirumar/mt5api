"""SQLite persistence for Phase 23 alerts, events, and notification deliveries."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Mapping

from sqlalchemy import delete, func, select

from ..database.models import Alert, AlertEvent, NotificationDelivery


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def alert_to_dict(row: Alert) -> dict[str, Any]:
    return {
        "id": row.id,
        "client_id": row.client_id,
        "name": row.name,
        "symbol": row.symbol,
        "alert_type": row.alert_type,
        "timeframe": row.timeframe,
        "condition": dict(row.condition_config or {}),
        "notification_channels": list(row.notification_channels or []),
        "enabled": bool(row.enabled),
        "status": row.status,
        "cooldown_seconds": int(row.cooldown_seconds or 0),
        "expires_at": _dt(row.expires_at),
        "created_at": _dt(row.created_at),
        "updated_at": _dt(row.updated_at),
        "last_triggered_at": _dt(row.last_triggered_at),
        "last_triggered_value": dict(row.last_triggered_value or {}) if row.last_triggered_value else None,
        "last_evaluated_at": _dt(row.last_evaluated_at),
        "runtime_state": dict(row.runtime_state or {}) if row.runtime_state else None,
    }


def event_to_dict(row: AlertEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "alert_id": row.alert_id,
        "client_id": row.client_id,
        "event_type": row.event_type,
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "severity": row.severity,
        "triggered_at": _dt(row.triggered_at),
        "dedupe_key": row.dedupe_key,
        "payload": dict(row.payload or {}),
        "delivery_status": row.delivery_status,
    }


def delivery_to_dict(row: NotificationDelivery) -> dict[str, Any]:
    return {
        "id": row.id,
        "event_id": row.event_id,
        "channel": row.channel,
        "status": row.status,
        "target": row.target,
        "attempts": int(row.attempts or 0),
        "last_attempt_at": _dt(row.last_attempt_at),
        "delivered_at": _dt(row.delivered_at),
        "error": row.error,
        "response_meta": dict(row.response_meta or {}) if row.response_meta else None,
    }


class AlertRepository:
    def __init__(self, session_factory: Any):
        self.session_factory = session_factory

    def create_alert(self, data: Mapping[str, Any]) -> dict[str, Any]:
        now = _now()
        condition = data.get("condition_config")
        if condition is None:
            condition = data.get("condition") or {}
        row = Alert(
            id=str(data.get("id") or uuid.uuid4()),
            client_id=data.get("client_id"),
            name=str(data["name"]),
            symbol=str(data["symbol"]),
            alert_type=str(data["alert_type"]),
            timeframe=data.get("timeframe"),
            condition_config=dict(condition),
            notification_channels=list(data.get("notification_channels") or ["telegram", "internal"]),
            enabled=bool(data.get("enabled", True)),
            status=str(data.get("status") or ("ACTIVE" if data.get("enabled", True) else "PAUSED")),
            cooldown_seconds=int(data.get("cooldown_seconds") or 0),
            expires_at=data.get("expires_at"),
            created_at=now,
            updated_at=now,
            runtime_state=dict(data.get("runtime_state") or {}),
        )
        with self.session_factory() as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return alert_to_dict(row)

    def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        with self.session_factory() as session:
            row = session.get(Alert, str(alert_id))
            return alert_to_dict(row) if row else None

    def list_alerts(
        self,
        *,
        symbol: str | None = None,
        status: str | None = None,
        enabled: bool | None = None,
        alert_type: str | None = None,
        client_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = select(Alert)
        if symbol:
            query = query.where(Alert.symbol == symbol)
        if status:
            query = query.where(Alert.status == status.upper())
        if enabled is not None:
            query = query.where(Alert.enabled.is_(bool(enabled)))
        if alert_type:
            query = query.where(Alert.alert_type == alert_type)
        if client_id:
            query = query.where(Alert.client_id == client_id)
        query = query.order_by(Alert.updated_at.desc()).offset(max(0, int(offset))).limit(max(1, min(int(limit), 500)))
        with self.session_factory() as session:
            rows = list(session.scalars(query).all())
        return [alert_to_dict(row) for row in rows]

    def update_alert(self, alert_id: str, updates: Mapping[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "name", "symbol", "alert_type", "timeframe", "condition_config", "notification_channels",
            "enabled", "status", "cooldown_seconds", "expires_at", "last_triggered_at",
            "last_triggered_value", "last_evaluated_at", "runtime_state", "client_id",
        }
        with self.session_factory() as session:
            row = session.get(Alert, str(alert_id))
            if row is None:
                return None
            for key, value in updates.items():
                if key in allowed:
                    setattr(row, key, value)
            row.updated_at = _now()
            session.commit()
            session.refresh(row)
            return alert_to_dict(row)

    def delete_alert(self, alert_id: str) -> bool:
        with self.session_factory() as session:
            row = session.get(Alert, str(alert_id))
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True

    def list_active_alerts(self) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            rows = list(
                session.scalars(
                    select(Alert).where(Alert.enabled.is_(True), Alert.status == "ACTIVE")
                ).all()
            )
        return [alert_to_dict(row) for row in rows]

    def count_alerts(self, *, symbol: str | None = None, active_only: bool = False) -> int:
        query = select(func.count(Alert.id))
        if symbol:
            query = query.where(Alert.symbol == symbol)
        if active_only:
            query = query.where(Alert.enabled.is_(True), Alert.status == "ACTIVE")
        with self.session_factory() as session:
            return int(session.scalar(query) or 0)

    def create_event(self, data: Mapping[str, Any]) -> dict[str, Any] | None:
        dedupe_key = data.get("dedupe_key")
        with self.session_factory() as session:
            if dedupe_key:
                existing = session.scalar(select(AlertEvent).where(AlertEvent.dedupe_key == dedupe_key))
                if existing is not None:
                    return None
            row = AlertEvent(
                id=str(data.get("id") or uuid.uuid4()),
                alert_id=data.get("alert_id"),
                client_id=data.get("client_id"),
                event_type=str(data["event_type"]),
                symbol=data.get("symbol"),
                timeframe=data.get("timeframe"),
                severity=str(data.get("severity") or "INFO"),
                triggered_at=data.get("triggered_at") or _now(),
                dedupe_key=dedupe_key,
                payload=dict(data.get("payload") or {}),
                delivery_status=str(data.get("delivery_status") or "PENDING"),
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return event_to_dict(row)

    def list_events(
        self,
        *,
        alert_id: str | None = None,
        symbol: str | None = None,
        event_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = select(AlertEvent)
        if alert_id:
            query = query.where(AlertEvent.alert_id == alert_id)
        if symbol:
            query = query.where(AlertEvent.symbol == symbol)
        if event_type:
            query = query.where(AlertEvent.event_type == event_type)
        query = query.order_by(AlertEvent.triggered_at.desc()).offset(max(0, int(offset))).limit(max(1, min(int(limit), 500)))
        with self.session_factory() as session:
            rows = list(session.scalars(query).all())
        return [event_to_dict(row) for row in rows]

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self.session_factory() as session:
            row = session.get(AlertEvent, str(event_id))
            return event_to_dict(row) if row else None

    def update_event_delivery_status(self, event_id: str, status: str) -> None:
        with self.session_factory() as session:
            row = session.get(AlertEvent, str(event_id))
            if row is None:
                return
            row.delivery_status = status
            session.commit()

    def create_delivery(self, data: Mapping[str, Any]) -> dict[str, Any]:
        row = NotificationDelivery(
            id=str(data.get("id") or uuid.uuid4()),
            event_id=str(data["event_id"]),
            channel=str(data["channel"]),
            status=str(data.get("status") or "PENDING"),
            target=data.get("target"),
            attempts=int(data.get("attempts") or 0),
            last_attempt_at=data.get("last_attempt_at"),
            delivered_at=data.get("delivered_at"),
            error=data.get("error"),
            response_meta=dict(data.get("response_meta") or {}) if data.get("response_meta") else None,
        )
        with self.session_factory() as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return delivery_to_dict(row)

    def update_delivery(self, delivery_id: str, updates: Mapping[str, Any]) -> dict[str, Any] | None:
        allowed = {"status", "target", "attempts", "last_attempt_at", "delivered_at", "error", "response_meta"}
        with self.session_factory() as session:
            row = session.get(NotificationDelivery, str(delivery_id))
            if row is None:
                return None
            for key, value in updates.items():
                if key in allowed:
                    setattr(row, key, value)
            session.commit()
            session.refresh(row)
            return delivery_to_dict(row)

    def list_deliveries(self, *, limit: int = 100, offset: int = 0, channel: str | None = None) -> list[dict[str, Any]]:
        query = select(NotificationDelivery)
        if channel:
            query = query.where(NotificationDelivery.channel == channel)
        query = query.order_by(NotificationDelivery.last_attempt_at.desc().nullslast(), NotificationDelivery.id.desc())
        query = query.offset(max(0, int(offset))).limit(max(1, min(int(limit), 500)))
        with self.session_factory() as session:
            rows = list(session.scalars(query).all())
        return [delivery_to_dict(row) for row in rows]

    def summarize(self) -> dict[str, Any]:
        with self.session_factory() as session:
            total = int(session.scalar(select(func.count(Alert.id))) or 0)
            active = int(session.scalar(select(func.count(Alert.id)).where(Alert.enabled.is_(True), Alert.status == "ACTIVE")) or 0)
            paused = int(session.scalar(select(func.count(Alert.id)).where(Alert.status == "PAUSED")) or 0)
            triggered = int(session.scalar(select(func.count(Alert.id)).where(Alert.status == "TRIGGERED")) or 0)
            expired = int(session.scalar(select(func.count(Alert.id)).where(Alert.status == "EXPIRED")) or 0)
            errored = int(session.scalar(select(func.count(Alert.id)).where(Alert.status == "ERROR")) or 0)
            events = int(session.scalar(select(func.count(AlertEvent.id))) or 0)
            deliveries = int(session.scalar(select(func.count(NotificationDelivery.id))) or 0)
            failed_deliveries = int(session.scalar(select(func.count(NotificationDelivery.id)).where(NotificationDelivery.status == "FAILED")) or 0)
        return {
            "total": total,
            "active": active,
            "paused": paused,
            "triggered": triggered,
            "expired": expired,
            "error": errored,
            "events": events,
            "deliveries": deliveries,
            "failed_deliveries": failed_deliveries,
        }

    def cleanup_retention(self, *, event_days: int, delivery_days: int) -> dict[str, int]:
        now = _now()
        result = {"events_deleted": 0, "deliveries_deleted": 0}
        with self.session_factory() as session:
            if event_days > 0:
                cutoff = now.timestamp() - event_days * 86400
                cutoff_dt = datetime.fromtimestamp(cutoff, timezone.utc)
                rows = list(session.scalars(select(AlertEvent.id).where(AlertEvent.triggered_at < cutoff_dt)).all())
                if rows:
                    session.execute(delete(AlertEvent).where(AlertEvent.id.in_(rows)))
                    result["events_deleted"] = len(rows)
            if delivery_days > 0:
                cutoff = now.timestamp() - delivery_days * 86400
                cutoff_dt = datetime.fromtimestamp(cutoff, timezone.utc)
                rows = list(session.scalars(select(NotificationDelivery.id).where(NotificationDelivery.last_attempt_at < cutoff_dt)).all())
                if rows:
                    session.execute(delete(NotificationDelivery).where(NotificationDelivery.id.in_(rows)))
                    result["deliveries_deleted"] = len(rows)
            if result["events_deleted"] or result["deliveries_deleted"]:
                session.commit()
        return result
