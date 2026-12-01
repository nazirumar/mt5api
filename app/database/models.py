"""SQLAlchemy ORM models. Tick data is intentionally not persisted by default.

Phase 21 adds bounded OHLC history persistence; ticks remain in memory only.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, Float, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ServiceEvent(Base):
    __tablename__ = "service_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(default=_now, index=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    level: Mapped[str] = mapped_column(String(16), default="INFO")
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class SymbolMetadata(Base):
    __tablename__ = "symbol_metadata"

    symbol: Mapped[str] = mapped_column(String(64), primary_key=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    digits: Mapped[int] = mapped_column(Integer, default=0)
    point: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(default=_now)


class CollectorStat(Base):
    __tablename__ = "collector_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(default=_now, index=True)
    symbols_polled: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    errors: Mapped[int] = mapped_column(Integer, default=0)


class SchemaMigration(Base):
    """One row per additive schema version; never rewritten once applied."""

    __tablename__ = "schema_migrations"

    version: Mapped[str] = mapped_column(String(64), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(default=_now)


class HistoricalCandle(Base):
    """Broker-native OHLC candle in UTC. Never fabricated or interpolated."""

    __tablename__ = "historical_candles"
    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "epoch", name="uq_historical_candle"),
        Index("ix_historical_candle_series", "symbol", "timeframe", "epoch"),
        Index("ix_historical_candle_symbol", "symbol"),
        Index("ix_historical_candle_timeframe", "timeframe"),
        Index("ix_historical_candle_epoch", "epoch"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    tick_volume: Mapped[int] = mapped_column(Integer, default=0)
    real_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spread: Mapped[int] = mapped_column(Integer, default=0)
    completed: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(16), default="mt5")
    retrieved_at: Mapped[datetime] = mapped_column(default=_now)
    verified_at: Mapped[datetime] = mapped_column(default=_now)
    quality_status: Mapped[str] = mapped_column(String(16), default="OK")


class HistoryGap(Base):
    """Persisted suspicious historical gap with repair lifecycle."""

    __tablename__ = "history_gaps"
    __table_args__ = (
        UniqueConstraint(
            "symbol", "timeframe", "gap_start", "gap_end", name="uq_history_gap"
        ),
        Index("ix_history_gap_series", "symbol", "timeframe", "status"),
        Index("ix_history_gap_status_severity", "status", "severity"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    gap_start: Mapped[int] = mapped_column(Integer, nullable=False)
    gap_end: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    severity: Mapped[str] = mapped_column(String(16), default="UNKNOWN")
    classification: Mapped[str] = mapped_column(String(24), default="UNKNOWN")
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    detected_at: Mapped[datetime] = mapped_column(default=_now)
    repaired_at: Mapped[datetime | None] = mapped_column(nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class HistoryRepairJob(Base):
    """Bounded repair request with sanitized diagnostics."""

    __tablename__ = "history_repair_jobs"
    __table_args__ = (
        Index("ix_history_job_status_priority", "status", "priority"),
        Index("ix_history_job_series", "symbol", "timeframe", "status"),
        Index("ix_history_job_requested", "requested_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    start_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    end_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    priority: Mapped[int] = mapped_column(Integer, default=0)
    requested_at: Mapped[datetime] = mapped_column(default=_now)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    updated_at: Mapped[datetime] = mapped_column(default=_now)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    fetched_count: Mapped[int] = mapped_column(Integer, default=0)
    stored_count: Mapped[int] = mapped_column(Integer, default=0)
    rejected_count: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[float | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Alert(Base):
    """Persistent market alert definition. Read-only observation, no trading."""

    __tablename__ = "alerts"
    __table_args__ = (
        Index("ix_alert_symbol_type_enabled", "symbol", "alert_type", "enabled"),
        Index("ix_alert_status_enabled", "status", "enabled"),
        Index("ix_alert_updated_at", "updated_at"),
        Index("ix_alert_client_id", "client_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    client_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    alert_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    timeframe: Mapped[str | None] = mapped_column(String(8), nullable=True)
    condition_config: Mapped[dict] = mapped_column(JSON, default=dict)
    notification_channels: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE", index=True)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)
    last_triggered_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_triggered_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_evaluated_at: Mapped[datetime | None] = mapped_column(nullable=True)
    runtime_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class AlertEvent(Base):
    """Immutable alert/feed event record; persisted before delivery attempts."""

    __tablename__ = "alert_events"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_alert_event_dedupe"),
        Index("ix_alert_event_alert_time", "alert_id", "triggered_at"),
        Index("ix_alert_event_type_time", "event_type", "triggered_at"),
        Index("ix_alert_event_symbol_time", "symbol", "triggered_at"),
        Index("ix_alert_event_client_time", "client_id", "triggered_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    alert_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    client_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(8), nullable=True)
    severity: Mapped[str] = mapped_column(String(16), default="INFO")
    triggered_at: Mapped[datetime] = mapped_column(default=_now, index=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    delivery_status: Mapped[str] = mapped_column(String(24), default="PENDING")


class NotificationDelivery(Base):
    """Per-channel delivery attempt record; never stores secrets."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        Index("ix_notification_status_attempt", "status", "last_attempt_at"),
        Index("ix_notification_channel_status", "channel", "status"),
        Index("ix_notification_event_channel", "event_id", "channel"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    target: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class IntelligenceEvent(Base):
    """Deterministic market intelligence event. No trading signals."""

    __tablename__ = "intelligence_events"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_intelligence_event_dedupe"),
        Index("ix_intel_event_symbol_time", "symbol", "timestamp_utc"),
        Index("ix_intel_event_type_time", "event_type", "timestamp_utc"),
        Index("ix_intel_event_symbol_type", "symbol", "event_type", "timestamp_utc"),
        Index("ix_intel_event_timeframe_time", "timeframe", "timestamp_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str | None] = mapped_column(String(8), nullable=True)
    timestamp_utc: Mapped[datetime] = mapped_column(default=_now, index=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    quality: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(64), default="Nazbeen MT5 Market Data API")
    rule_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(180), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class IntelligenceState(Base):
    """Latest per-symbol/timeframe intelligence state snapshot."""

    __tablename__ = "intelligence_state"
    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "state_type", name="uq_intel_state"),
        Index("ix_intel_state_symbol_tf", "symbol", "timeframe"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    state_type: Mapped[str] = mapped_column(String(32), nullable=False)  # structure|regime|session|mtf
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(default=_now)


class IntelligenceZone(Base):
    """Persisted liquidity/FVG/reference zone."""

    __tablename__ = "intelligence_zones"
    __table_args__ = (
        Index("ix_intel_zone_symbol_tf_status", "symbol", "timeframe", "status"),
        Index("ix_intel_zone_type_status", "zone_type", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str | None] = mapped_column(String(8), nullable=True)
    zone_type: Mapped[str] = mapped_column(String(32), nullable=False)  # fvg|liquidity|level
    direction: Mapped[str | None] = mapped_column(String(16), nullable=True)
    upper: Mapped[float] = mapped_column(Float, nullable=False)
    lower: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)
