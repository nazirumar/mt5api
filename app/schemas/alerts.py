"""Schemas for Phase 23 market alert configuration and lifecycle APIs."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

AlertType = Literal[
    "price_above",
    "price_below",
    "price_crossing",
    "price_approaching",
    "candle_close",
    "candle_body_size",
    "candle_range",
    "candle_direction",
    "spread_above",
    "spread_spike",
    "data_stale",
    "data_recovered",
    "symbol_unavailable",
    "quality_degraded",
    "ema_crossover",
    "atr_threshold",
]
AlertStatus = Literal["ACTIVE", "PAUSED", "TRIGGERED", "EXPIRED", "ERROR"]
NotificationChannel = Literal["telegram", "internal"]
Severity = Literal["INFO", "WARNING", "CRITICAL"]

_SYMBOL_RE = r"^[A-Za-z0-9._#-]+$"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_channels(values: list[str] | None) -> list[str]:
    if not values:
        return ["telegram", "internal"]
    seen: list[str] = []
    for value in values:
        item = str(value).strip().lower()
        if item and item not in seen:
            seen.append(item)
    return seen or ["telegram", "internal"]


class AlertCondition(BaseModel):
    """Type-specific condition. Fields are validated by AlertCreate/Update."""

    model_config = {"extra": "forbid"}

    target_price: float | None = Field(default=None, gt=0)
    approach_distance: float | None = Field(default=None, gt=0)
    approach_unit: Literal["price", "points", "pips", "percent"] | None = None
    price_source: Literal["bid", "ask", "mid", "last"] = "mid"

    body_min_points: float | None = Field(default=None, gt=0)
    body_max_points: float | None = Field(default=None, gt=0)
    range_min_points: float | None = Field(default=None, gt=0)
    range_max_points: float | None = Field(default=None, gt=0)
    direction: Literal["bullish", "bearish"] | None = None

    spread_points: float | None = Field(default=None, gt=0)
    spread_pips: float | None = Field(default=None, gt=0)
    spike_multiplier: float | None = Field(default=None, gt=1)

    stale_seconds: float | None = Field(default=None, gt=0)
    unavailable_seconds: float | None = Field(default=None, gt=0)
    quality_below: float | None = Field(default=None, ge=0, le=100)

    ema_fast: int | None = Field(default=None, ge=2, le=500)
    ema_slow: int | None = Field(default=None, ge=3, le=1000)
    crossover_direction: Literal["bullish", "bearish", "any"] | None = None
    atr_period: int | None = Field(default=None, ge=2, le=500)
    atr_min: float | None = Field(default=None, gt=0)
    atr_max: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_ema(self) -> "AlertCondition":
        if self.ema_fast and self.ema_slow and self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be less than ema_slow")
        if self.body_min_points and self.body_max_points and self.body_min_points > self.body_max_points:
            raise ValueError("body_min_points must be <= body_max_points")
        if self.range_min_points and self.range_max_points and self.range_min_points > self.range_max_points:
            raise ValueError("range_min_points must be <= range_max_points")
        if self.atr_min and self.atr_max and self.atr_min > self.atr_max:
            raise ValueError("atr_min must be <= atr_max")
        return self


class AlertBase(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    symbol: str = Field(min_length=1, max_length=64, pattern=_SYMBOL_RE)
    alert_type: AlertType
    timeframe: str | None = Field(default=None, max_length=8)
    condition: AlertCondition = Field(default_factory=AlertCondition)
    notification_channels: list[NotificationChannel] = Field(default_factory=lambda: ["telegram", "internal"])
    cooldown_seconds: int = Field(default=0, ge=0, le=604_800)
    expires_at: datetime | str | None = None
    enabled: bool = True

    @field_validator("notification_channels", mode="before")
    @classmethod
    def _channels(cls, value: Any) -> list[str]:
        if value is None:
            return ["telegram", "internal"]
        if isinstance(value, str):
            value = [value]
        return _normalize_channels(list(value))

    @field_validator("expires_at")
    @classmethod
    def _expires(cls, value: datetime | str | None) -> datetime | None:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            value = datetime.fromisoformat(text)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _validate_type(self) -> "AlertBase":
        tf_types = {
            "candle_close",
            "candle_body_size",
            "candle_range",
            "candle_direction",
            "ema_crossover",
            "atr_threshold",
        }
        if self.alert_type in tf_types and not self.timeframe:
            raise ValueError("timeframe is required for this alert type")
        c = self.condition
        if self.alert_type == "price_above" and c.target_price is None:
            raise ValueError("target_price is required for price_above")
        if self.alert_type == "price_below" and c.target_price is None:
            raise ValueError("target_price is required for price_below")
        if self.alert_type == "price_crossing" and c.target_price is None:
            raise ValueError("target_price is required for price_crossing")
        if self.alert_type == "price_approaching":
            if c.target_price is None or c.approach_distance is None:
                raise ValueError("target_price and approach_distance are required for price_approaching")
            if c.approach_unit is None:
                c.approach_unit = "price"
        if self.alert_type == "candle_body_size" and c.body_min_points is None and c.body_max_points is None:
            raise ValueError("body_min_points or body_max_points is required")
        if self.alert_type == "candle_range" and c.range_min_points is None and c.range_max_points is None:
            raise ValueError("range_min_points or range_max_points is required")
        if self.alert_type == "candle_direction" and c.direction is None:
            raise ValueError("direction is required for candle_direction")
        if self.alert_type == "spread_above" and c.spread_points is None and c.spread_pips is None:
            raise ValueError("spread_points or spread_pips is required")
        if self.alert_type == "spread_spike" and c.spike_multiplier is None:
            raise ValueError("spike_multiplier is required for spread_spike")
        if self.alert_type == "data_stale" and c.stale_seconds is None:
            raise ValueError("stale_seconds is required for data_stale")
        if self.alert_type == "symbol_unavailable" and c.unavailable_seconds is None:
            c.unavailable_seconds = 60.0
        if self.alert_type == "quality_degraded" and c.quality_below is None:
            c.quality_below = 60.0
        if self.alert_type == "ema_crossover":
            if c.ema_fast is None or c.ema_slow is None:
                raise ValueError("ema_fast and ema_slow are required for ema_crossover")
            if c.crossover_direction is None:
                c.crossover_direction = "any"
        if self.alert_type == "atr_threshold":
            if c.atr_period is None:
                c.atr_period = 14
            if c.atr_min is None and c.atr_max is None:
                raise ValueError("atr_min or atr_max is required for atr_threshold")
        if self.expires_at and self.expires_at <= _utc_now():
            raise ValueError("expires_at must be in the future")
        return self


class AlertCreate(AlertBase):
    pass


class AlertUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=120)
    symbol: str | None = Field(default=None, min_length=1, max_length=64, pattern=_SYMBOL_RE)
    alert_type: AlertType | None = None
    timeframe: str | None = Field(default=None, max_length=8)
    condition: AlertCondition | None = None
    notification_channels: list[NotificationChannel] | None = None
    cooldown_seconds: int | None = Field(default=None, ge=0, le=604_800)
    expires_at: datetime | str | None = None
    enabled: bool | None = None
    status: AlertStatus | None = None

    @field_validator("notification_channels", mode="before")
    @classmethod
    def _channels(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            value = [value]
        return _normalize_channels(list(value))

    @field_validator("expires_at")
    @classmethod
    def _expires(cls, value: datetime | str | None) -> datetime | None:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            value = datetime.fromisoformat(text)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class AlertRecord(BaseModel):
    id: str
    client_id: str | None = None
    name: str
    symbol: str
    alert_type: str
    timeframe: str | None = None
    condition: dict[str, Any] = Field(default_factory=dict)
    notification_channels: list[str] = Field(default_factory=list)
    enabled: bool
    status: str
    cooldown_seconds: int = 0
    expires_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    last_triggered_at: str | None = None
    last_triggered_value: dict[str, Any] | None = None
    last_evaluated_at: str | None = None


class AlertListResponse(BaseModel):
    alerts: list[AlertRecord] = Field(default_factory=list)
    count: int = 0


class AlertEventRecord(BaseModel):
    id: str
    alert_id: str | None = None
    event_type: str
    symbol: str | None = None
    timeframe: str | None = None
    severity: str
    triggered_at: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    delivery_status: str = "PENDING"


class AlertHealthResponse(BaseModel):
    engine: dict[str, Any] = Field(default_factory=dict)
    alerts: dict[str, Any] = Field(default_factory=dict)
    events: dict[str, Any] = Field(default_factory=dict)
    notifications: dict[str, Any] = Field(default_factory=dict)
    telegram: dict[str, Any] = Field(default_factory=dict)
