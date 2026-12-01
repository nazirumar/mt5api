"""Lightweight, idempotent schema versioning for additive SQLite changes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .models import Base, SchemaMigration, ServiceEvent

HISTORY_SCHEMA_VERSION = "2026-11-28-history-v1"
ALERTS_SCHEMA_VERSION = "2026-12-01-alerts-v1"
INTELLIGENCE_SCHEMA_VERSION = "2026-12-08-intelligence-v1"


def _record_migration_event(
    engine: Any, message: str, level: str, *, kind: str = "history_migration", version: str = HISTORY_SCHEMA_VERSION
) -> None:
    """Record a migration diagnostic without raising into startup."""
    try:
        with Session(engine) as session:
            session.add(
                ServiceEvent(
                    timestamp=datetime.now(timezone.utc),
                    kind=kind,
                    level=level,
                    message=message[:1000],
                    details={"version": version},
                )
            )
            session.commit()
    except Exception:
        pass


def ensure_history_schema(engine: Any) -> dict[str, Any]:
    """Create Phase 21 tables/indexes and record the version marker once.

    ``create_all`` only creates missing objects; it never drops, alters, or
    deletes existing data. Re-running this function is a safe no-op.
    """
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            existing = session.scalar(
                select(SchemaMigration).where(SchemaMigration.version == HISTORY_SCHEMA_VERSION)
            )
            if existing is not None:
                return {
                    "version": HISTORY_SCHEMA_VERSION,
                    "applied": False,
                    "already_applied": True,
                }
            statement = sqlite_insert(SchemaMigration).values(
                version=HISTORY_SCHEMA_VERSION,
                applied_at=datetime.now(timezone.utc),
            )
            session.execute(statement.on_conflict_do_nothing(index_elements=["version"]))
            session.commit()
        _record_migration_event(engine, "Applied historical cache schema", "INFO")
        return {
            "version": HISTORY_SCHEMA_VERSION,
            "applied": True,
            "already_applied": False,
        }
    except Exception as exc:  # pragma: no cover - defensive startup guard
        _record_migration_event(engine, f"History schema migration failed: {type(exc).__name__}", "ERROR")
        return {
            "version": HISTORY_SCHEMA_VERSION,
            "applied": False,
            "already_applied": False,
            "error": type(exc).__name__,
        }


def ensure_alerts_schema(engine: Any) -> dict[str, Any]:
    """Create Phase 23 alert tables/indexes and record the version marker once."""
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            existing = session.scalar(
                select(SchemaMigration).where(SchemaMigration.version == ALERTS_SCHEMA_VERSION)
            )
            if existing is not None:
                return {
                    "version": ALERTS_SCHEMA_VERSION,
                    "applied": False,
                    "already_applied": True,
                }
            statement = sqlite_insert(SchemaMigration).values(
                version=ALERTS_SCHEMA_VERSION,
                applied_at=datetime.now(timezone.utc),
            )
            session.execute(statement.on_conflict_do_nothing(index_elements=["version"]))
            session.commit()
        _record_migration_event(
            engine,
            "Applied alerts schema",
            "INFO",
            kind="alerts_migration",
            version=ALERTS_SCHEMA_VERSION,
        )
        return {
            "version": ALERTS_SCHEMA_VERSION,
            "applied": True,
            "already_applied": False,
        }
    except Exception as exc:  # pragma: no cover - defensive startup guard
        _record_migration_event(
            engine,
            f"Alerts schema migration failed: {type(exc).__name__}",
            "ERROR",
            kind="alerts_migration",
            version=ALERTS_SCHEMA_VERSION,
        )
        return {
            "version": ALERTS_SCHEMA_VERSION,
            "applied": False,
            "already_applied": False,
            "error": type(exc).__name__,
        }


def ensure_intelligence_schema(engine: Any) -> dict[str, Any]:
    """Create Phase 24 intelligence tables/indexes and record version marker once."""
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            existing = session.scalar(
                select(SchemaMigration).where(SchemaMigration.version == INTELLIGENCE_SCHEMA_VERSION)
            )
            if existing is not None:
                return {
                    "version": INTELLIGENCE_SCHEMA_VERSION,
                    "applied": False,
                    "already_applied": True,
                }
            statement = sqlite_insert(SchemaMigration).values(
                version=INTELLIGENCE_SCHEMA_VERSION,
                applied_at=datetime.now(timezone.utc),
            )
            session.execute(statement.on_conflict_do_nothing(index_elements=["version"]))
            session.commit()
        _record_migration_event(
            engine,
            "Applied intelligence schema",
            "INFO",
            kind="intelligence_migration",
            version=INTELLIGENCE_SCHEMA_VERSION,
        )
        return {
            "version": INTELLIGENCE_SCHEMA_VERSION,
            "applied": True,
            "already_applied": False,
        }
    except Exception as exc:  # pragma: no cover - defensive startup guard
        _record_migration_event(
            engine,
            f"Intelligence schema migration failed: {type(exc).__name__}",
            "ERROR",
            kind="intelligence_migration",
            version=INTELLIGENCE_SCHEMA_VERSION,
        )
        return {
            "version": INTELLIGENCE_SCHEMA_VERSION,
            "applied": False,
            "already_applied": False,
            "error": type(exc).__name__,
        }


__all__ = [
    "HISTORY_SCHEMA_VERSION",
    "ALERTS_SCHEMA_VERSION",
    "INTELLIGENCE_SCHEMA_VERSION",
    "ensure_history_schema",
    "ensure_alerts_schema",
    "ensure_intelligence_schema",
]
