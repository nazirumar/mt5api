"""Phase 21 configuration and additive SQLite schema tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.database.migrations import HISTORY_SCHEMA_VERSION, ensure_history_schema
from app.database.models import Base, HistoricalCandle, HistoryGap, HistoryRepairJob, SchemaMigration

EXPECTED_TABLES = {
    "service_events",
    "symbol_metadata",
    "collector_stats",
    "schema_migrations",
    "historical_candles",
    "history_gaps",
    "history_repair_jobs",
}


def test_migration_is_additive_and_idempotent(settings: Settings):
    engine = create_engine(f"sqlite:///{settings.database_path.as_posix()}")
    database = {
        "engine": engine,
        "session_factory": sessionmaker(bind=engine, expire_on_commit=False),
    }
    first = ensure_history_schema(engine)
    second = ensure_history_schema(engine)

    assert first == {
        "version": HISTORY_SCHEMA_VERSION,
        "applied": True,
        "already_applied": False,
    }
    assert second["already_applied"] is True

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert EXPECTED_TABLES <= tables

    unique_constraints = inspector.get_unique_constraints("historical_candles")
    assert any(
        set(constraint["column_names"]) == {"symbol", "timeframe", "epoch"}
        for constraint in unique_constraints
    )
    indexes = {index["name"] for index in inspector.get_indexes("historical_candles")}
    assert {"ix_historical_candle_series", "ix_historical_candle_epoch"} <= indexes

    with database["session_factory"]() as session:
        marker = session.get(SchemaMigration, HISTORY_SCHEMA_VERSION)
        assert marker is not None
        session.add(
            HistoricalCandle(
                symbol="EURUSDm", timeframe="M5", epoch=100,
                open=1.0, high=1.1, low=0.9, close=1.05,
            )
        )
        session.commit()

    ensure_history_schema(engine)
    with engine.connect() as connection:
        count = connection.execute(
            text("SELECT COUNT(*) FROM historical_candles WHERE epoch = 100")
        ).scalar_one()
    assert count == 1


def test_history_models_have_no_forbidden_reliability_class_name():
    names = [mapper.class_.__name__ for mapper in Base.registry.mappers]
    assert not any("Reliability" in name for name in names)


def test_history_config_defaults_and_relationships(settings: Settings):
    assert settings.HISTORY_CACHE_ENABLED is True
    assert settings.HISTORY_CACHE_RETENTION_DAYS == 0
    assert settings.HISTORY_REPAIR_MAX_CONCURRENT <= settings.HISTORY_REPAIR_QUEUE_MAX
    assert settings.HISTORY_REPAIR_MAX_CANDLES <= settings.HISTORY_FETCH_MAX_CANDLES
    assert settings.HISTORY_CACHE_MAX_CANDLES_PER_SERIES <= settings.HISTORY_CACHE_MAX_TOTAL_CANDLES
    options = settings.public_summary()
    assert options["history_cache_enabled"] is True
    assert options["history_cache_retention_days"] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("MAX_CANDLE_LIMIT", 5),
        ("HISTORY_REPAIR_MAX_CANDLES", 10000),
        ("HISTORY_CACHE_MAX_CANDLES_PER_SERIES", 1_000_000),
        ("HISTORY_REPAIR_MAX_CONCURRENT", 1000),
        ("HISTORY_CACHE_FRESHNESS_SECONDS", 0),
        ("HISTORY_REPAIR_QUEUE_MAX", 0),
    ],
)
def test_invalid_history_configuration_is_rejected(settings: Settings, field: str, value: object):
    payload = settings.model_dump()
    payload[field] = value
    with pytest.raises(ValidationError):
        Settings(**payload)


def test_history_documentation_and_env_examples_exist():
    root = Path(__file__).resolve().parents[1]
    env = (root / ".env.example").read_text(encoding="utf-8")
    for name in (
        "HISTORY_CACHE_ENABLED",
        "HISTORY_CACHE_RETENTION_DAYS",
        "HISTORY_REPAIR_MAX_CANDLES",
        "HISTORY_REPAIR_QUEUE_MAX",
    ):
        assert name in env

    doc = root / "docs" / "PHASE_21_HISTORICAL_CACHE_AND_GAP_REPAIR.md"
    assert doc.exists()
    text = doc.read_text(encoding="utf-8")
    assert "no live broker" in text.lower()
    assert "never fabricates" in text.lower()
    assert "NEXT_PUBLIC_API_KEY" not in text
    assert "NEXT_PUBLIC_MT5_API_KEY" not in text
