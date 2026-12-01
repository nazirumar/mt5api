"""Persistence helpers for intelligence events/state/zones."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..database.models import IntelligenceEvent, IntelligenceState, IntelligenceZone


class IntelligenceRepository:
    def __init__(self, session_factory: Any):
        self.session_factory = session_factory

    def add_event(self, envelope: dict[str, Any], dedupe_key: str | None = None) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        row = IntelligenceEvent(
            id=str(envelope.get("event_id")),
            event_type=str(envelope.get("event_type")),
            symbol=str(envelope.get("symbol")),
            timeframe=envelope.get("timeframe"),
            timestamp_utc=now,
            data=dict(envelope.get("data") or {}),
            quality=dict(envelope.get("quality") or {}),
            source=str(envelope.get("source") or "Nazbeen MT5 Market Data API"),
            rule_id=envelope.get("rule_id"),
            dedupe_key=dedupe_key,
            created_at=now,
        )
        try:
            with self.session_factory() as session:
                session.add(row)
                session.commit()
                session.refresh(row)
                return self._event_to_dict(row)
        except IntegrityError:
            return None
        except Exception:
            return None

    def list_events(self, *, symbol: str | None = None, event_type: str | None = None, timeframe: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            stmt = select(IntelligenceEvent).order_by(IntelligenceEvent.timestamp_utc.desc(), IntelligenceEvent.created_at.desc())
            if symbol:
                stmt = stmt.where(IntelligenceEvent.symbol == str(symbol).upper())
            if event_type:
                stmt = stmt.where(IntelligenceEvent.event_type == str(event_type))
            if timeframe:
                stmt = stmt.where(IntelligenceEvent.timeframe == str(timeframe).upper())
            stmt = stmt.limit(max(1, min(int(limit), 2000)))
            rows = session.scalars(stmt).all()
            return [self._event_to_dict(r) for r in rows]

    def count_events(self) -> int:
        from sqlalchemy import func
        with self.session_factory() as session:
            return int(session.scalar(select(func.count()).select_from(IntelligenceEvent)) or 0)

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self.session_factory() as session:
            row = session.get(IntelligenceEvent, str(event_id))
            return self._event_to_dict(row) if row else None

    def _event_to_dict(self, row: IntelligenceEvent) -> dict[str, Any]:
        return {
            "event_id": row.id,
            "event_type": row.event_type,
            "symbol": row.symbol,
            "timeframe": row.timeframe,
            "timestamp": row.timestamp_utc.isoformat().replace("+00:00", "Z") if row.timestamp_utc else None,
            "data": dict(row.data or {}),
            "quality": dict(row.quality or {}),
            "source": row.source,
            "rule_id": row.rule_id,
        }
