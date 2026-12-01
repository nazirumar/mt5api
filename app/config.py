"""Configuration loading and validation.

All settings are read from the process environment, with ``.env`` used as a
fallback.  Credentials are never written to source code or logs.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import BaseModel, Field, field_validator, model_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_environment() -> None:
    """Merge ``.env`` into os.environ without overriding real env vars."""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    for key, value in dotenv_values(env_path).items():
        if value is not None and key not in os.environ:
            os.environ[key] = value


_load_environment()


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _csv(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _parse_freshness_profiles(value: Any) -> dict[str, tuple[float, float]]:
    """Parse ``PATTERN=stale_seconds:expired_seconds`` entries."""
    result: dict[str, tuple[float, float]] = {}
    for item in _csv(value):
        pattern, separator, span = item.partition("=")
        stale_text, colon, expired_text = span.partition(":")
        if not separator or not colon or not pattern.strip():
            raise ValueError(f"Invalid DQ_FRESHNESS_PROFILES entry: {item}")
        stale, expired = float(stale_text), float(expired_text)
        if stale <= 0 or expired <= stale:
            raise ValueError(f"Invalid freshness window in entry: {item}")
        result[pattern.strip().upper()] = (stale, expired)
    if "DEFAULT" not in result:
        raise ValueError("DQ_FRESHNESS_PROFILES must include DEFAULT")
    return result


def _parse_hour_windows(value: Any) -> list[tuple[int, int]]:
    """Parse ``start-end`` UTC hour windows; end is exclusive and may wrap."""
    windows: list[tuple[int, int]] = []
    for item in _csv(value):
        start_text, separator, end_text = item.partition("-")
        if not separator:
            raise ValueError(f"Invalid UTC hour window: {item}")
        try:
            start, end = int(start_text.strip()), int(end_text.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid UTC hour window: {item}") from exc
        if not (0 <= start <= 23 and 0 <= end <= 23):
            raise ValueError(f"UTC hour window out of range: {item}")
        windows.append((start, end))
    return windows


def _parse_quality_weights(value: Any) -> dict[str, float]:
    """Parse ``check=weight`` entries used by the reliability score."""
    weights: dict[str, float] = {}
    for item in _csv(value):
        name, separator, weight_text = item.partition("=")
        if not separator or not name.strip():
            raise ValueError(f"Invalid DQ_QUALITY_WEIGHTS entry: {item}")
        try:
            weight = float(weight_text)
        except ValueError as exc:
            raise ValueError(f"Invalid quality weight: {item}") from exc
        if weight <= 0:
            raise ValueError(f"Quality weight must be positive: {item}")
        weights[name.strip()] = weight
    if not weights:
        raise ValueError("DQ_QUALITY_WEIGHTS must not be empty")
    return weights


class Settings(BaseModel):
    """Validated application settings.

    Field names intentionally match the environment variable names from
    ``.env.example`` so configuration is unsurprising for operators.
    """

    APP_NAME: str = "Nazbeen MT5 Market Data API"
    APP_ENV: str = "production"
    APP_VERSION: str = "1.0.0"

    API_HOST: str = "127.0.0.1"
    API_PORT: int = Field(default=8080, ge=1, le=65535)
    API_KEY: str = "CHANGE_ME_TO_A_RANDOM_SECRET"
    API_KEY_PREVIOUS: str = ""
    API_KEY_HEADER: str = "X-API-Key"

    LOCAL_DOMAIN: str = "mt5.nazbeen.test"
    ENABLE_CADDY: bool = True
    ALLOW_LAN_ACCESS: bool = False
    CORS_ORIGINS: list[str] = Field(default_factory=lambda: ["http://mt5.nazbeen.test", "http://127.0.0.1:8080"])

    MT5_PATH: str = ""
    MT5_LOGIN: int | None = None
    MT5_PASSWORD: str = ""
    MT5_SERVER: str = ""
    # MT5 timestamps encode broker server time. Set an IANA timezone or a
    # fixed UTC offset so history is exported in real UTC.
    MT5_SERVER_TIMEZONE: str = ""
    MT5_SERVER_UTC_OFFSET_MINUTES: int | None = None
    MT5_START_TERMINAL: bool = True
    MT5_INIT_TIMEOUT: int = Field(default=60, ge=1, le=600)
    MT5_RECONNECT_INTERVAL: float = Field(default=5.0, gt=0)
    MT5_MAX_RECONNECT_INTERVAL: float = Field(default=60.0, gt=0)
    MT5_MAX_RECONNECT_ATTEMPTS: int = Field(default=10, ge=1, le=1000)

    MARKET_POLL_INTERVAL: float = Field(default=0.5, gt=0)
    QUOTE_STALE_MULTIPLIER: float = Field(default=3.0, gt=0)
    WATCHED_SYMBOLS: list[str] = Field(default_factory=list)
    DEFAULT_CANDLE_LIMIT: int = Field(default=500, ge=1, le=10000)
    MAX_CANDLE_LIMIT: int = Field(default=5000, ge=1, le=100000)
    MAX_TICK_RECORDS: int = Field(default=10000, ge=1, le=200000)
    MAX_CANDLE_RANGE_DAYS: int = Field(default=365, ge=1, le=3650)
    MAX_TICK_RANGE_DAYS: int = Field(default=30, ge=1, le=365)
    HISTORY_RATE_LIMIT_PER_MINUTE: int = Field(default=30, ge=1, le=1000)
    HISTORY_MAX_CONCURRENT: int = Field(default=2, ge=1, le=16)
    CANDLE_STREAM_ENABLED: bool = True
    CANDLE_STREAM_MAX_SUBSCRIPTIONS: int = Field(default=50, ge=1, le=500)

    # Phase 18: deterministic market context engine. All thresholds are
    # configurable; defaults are conservative and require no extra packages.
    CONTEXT_DEFAULT_TIMEFRAME: str = "M5"
    CONTEXT_DEFAULT_LOOKBACK: int = Field(default=100, ge=5, le=10000)
    CONTEXT_MAX_LOOKBACK: int = Field(default=500, ge=5, le=10000)
    CONTEXT_MAX_TIMEFRAMES: int = Field(default=4, ge=1, le=10)
    CONTEXT_MAX_RETURN_CANDLES: int = Field(default=25, ge=1, le=200)
    CONTEXT_MIN_CANDLES: int = Field(default=10, ge=5, le=500)
    CONTEXT_SYMBOL_INFO_CACHE_SECONDS: float = Field(default=300.0, gt=0)
    CONTEXT_CANDLE_CACHE_SECONDS: float = Field(default=30.0, gt=0)
    CONTEXT_QUOTE_VERY_STALE_MULTIPLIER: float = Field(default=6.0, gt=0)
    CONTEXT_SESSION_TIMEZONE: str = "UTC"
    # Optional "London=7-16,New York=12-21,Sydney=21-6" override.
    CONTEXT_SESSION_WINDOWS: str = ""
    CONTEXT_TREND_LOOKBACK: int = Field(default=50, ge=5, le=1000)
    CONTEXT_TREND_FAST_SMA: int = Field(default=10, ge=2, le=200)
    CONTEXT_TREND_SLOW_SMA: int = Field(default=30, ge=3, le=1000)
    CONTEXT_TREND_SLOPE_THRESHOLD: float = Field(default=0.0005, ge=0)
    CONTEXT_TREND_CONSISTENCY_THRESHOLD: float = Field(default=0.6, ge=0.5, le=1.0)
    CONTEXT_ATR_PERIOD: int = Field(default=14, ge=2, le=500)
    CONTEXT_REGIME_VOLATILE_ATR_PERCENT: float = Field(default=1.5, gt=0)
    CONTEXT_REGIME_QUIET_ATR_PERCENT: float = Field(default=0.15, gt=0)
    CONTEXT_REGIME_EXPANSION_RATIO: float = Field(default=1.6, gt=0)
    CONTEXT_REGIME_CONTRACTION_RATIO: float = Field(default=0.75, gt=0)
    CONTEXT_REGIME_TREND_ATR_MOVE: float = Field(default=2.0, gt=0)
    CONTEXT_REGIME_RANGING_BODY_RATIO: float = Field(default=0.5, ge=0, le=1.0)
    CONTEXT_MOMENTUM_LOOKBACK: int = Field(default=5, ge=2, le=200)
    CONTEXT_MOMENTUM_WEAK_ATR_MULTIPLIER: float = Field(default=0.3, gt=0)
    CONTEXT_MOMENTUM_STRONG_ATR_MULTIPLIER: float = Field(default=2.0, gt=0)
    CONTEXT_VOLATILITY_VERY_LOW_ATR_PERCENT: float = Field(default=0.15, gt=0)
    CONTEXT_VOLATILITY_LOW_ATR_PERCENT: float = Field(default=0.35, gt=0)
    CONTEXT_VOLATILITY_HIGH_ATR_PERCENT: float = Field(default=1.5, gt=0)
    CONTEXT_VOLATILITY_VERY_HIGH_ATR_PERCENT: float = Field(default=3.0, gt=0)
    CONTEXT_VOLATILITY_PERCENTILE_WINDOW: int = Field(default=50, ge=5, le=1000)
    CONTEXT_CANDLE_STRUCTURE_LIMIT: int = Field(default=3, ge=1, le=50)
    CONTEXT_CANDLE_STRONG_BODY_RATIO: float = Field(default=0.7, ge=0.5, le=1.0)
    CONTEXT_CANDLE_SMALL_BODY_RATIO: float = Field(default=0.15, ge=0, le=0.5)
    CONTEXT_CANDLE_DOJI_RATIO: float = Field(default=0.05, ge=0, le=0.2)
    CONTEXT_CANDLE_WICK_RATIO: float = Field(default=0.5, ge=0, le=1.0)
    CONTEXT_PRICE_POSITION_LOOKBACK: int = Field(default=50, ge=5, le=1000)
    CONTEXT_PRICE_POSITION_LOWER_ZONE_PERCENT: float = Field(default=25.0, ge=1, le=49)
    CONTEXT_PRICE_POSITION_UPPER_ZONE_PERCENT: float = Field(default=75.0, ge=51, le=99)
    CONTEXT_SPREAD_LOOKBACK: int = Field(default=20, ge=2, le=200)
    CONTEXT_SPREAD_ELEVATED_RATIO: float = Field(default=1.5, gt=0)
    CONTEXT_SPREAD_ABNORMAL_RATIO: float = Field(default=3.0, gt=0)
    CONTEXT_DATA_QUALITY_MIN_SCORE: int = Field(default=50, ge=0, le=100)
    CONTEXT_DATA_QUALITY_GOOD_SCORE: int = Field(default=75, ge=0, le=100)
    CONTEXT_DATA_QUALITY_EXCELLENT_SCORE: int = Field(default=90, ge=0, le=100)

    # Phase 19: multi-timeframe snapshot engine. All retrieval stays sequential
    # and reuses the Phase 18 caches; these values bound request cost and size.
    SNAPSHOT_DEFAULT_TIMEFRAMES: str = "M1,M5,M15,H1,H4,D1"
    SNAPSHOT_MAX_TIMEFRAMES: int = Field(default=7, ge=1, le=20)
    SNAPSHOT_DEFAULT_LIMIT: int = Field(default=100, ge=1, le=5000)
    SNAPSHOT_MAX_LIMIT: int = Field(default=500, ge=1, le=5000)
    SNAPSHOT_MAX_CANDLES_PER_TIMEFRAME: int = Field(default=100, ge=1, le=5000)
    SNAPSHOT_SYNC_TIGHT_SECONDS: float = Field(default=2.0, ge=0)
    SNAPSHOT_ACCEPTABLE_SYNC_SECONDS: float = Field(default=10.0, ge=0)
    SNAPSHOT_CANDLE_FRESH_CURRENT_MULTIPLIER: float = Field(default=2.0, gt=0)
    SNAPSHOT_CANDLE_FRESH_STALE_MULTIPLIER: float = Field(default=5.0, gt=0)
    SNAPSHOT_MIN_ALIGNED_TIMEFRAMES: int = Field(default=2, ge=1, le=20)
    SNAPSHOT_ALIGNMENT_DOMINANT_RATIO: float = Field(default=0.6, ge=0.5, le=1.0)
    SNAPSHOT_CONFLICT_REVERSALS: int = Field(default=1, ge=1, le=20)

    # Phase 20: deterministic feed reliability. Observations come from the
    # existing collector; these values bound memory, event volume and sensitivity.
    DQ_DEFAULT_TIMEFRAME: str = "M5"
    DQ_MAX_LOOKBACK: int = Field(default=200, ge=10, le=2000)
    DQ_FRESHNESS_PROFILES: str = (
        "DEFAULT=30:90,EUR*=20:60,GBP*=20:60,USD*=20:60,"
        "XAU*=90:300,XAG*=90:300,BTC*=300:900"
    )
    DQ_QUIET_FRESHNESS_MULTIPLIER: float = Field(default=3.0, ge=1.0, le=100.0)
    DQ_WEEKEND_FRESHNESS_MULTIPLIER: float = Field(default=8.0, ge=1.0, le=100.0)
    DQ_ACTIVE_UTC_WINDOWS: str = "7-16,12-21"
    DQ_FUTURE_TOLERANCE_SECONDS: float = Field(default=10.0, ge=0.0, le=3600.0)
    DQ_FROZEN_WINDOW_SECONDS: float = Field(default=300.0, ge=30.0, le=86400.0)
    DQ_FROZEN_MIN_OBSERVATIONS: int = Field(default=4, ge=2, le=100)
    DQ_FROZEN_ALL_SYMBOLS_RATIO: float = Field(default=0.8, ge=0.1, le=1.0)
    DQ_CANDLE_GAP_TOLERANCE_SECONDS: float = Field(default=0.0, ge=0.0, le=86400.0)
    DQ_GAP_LOW_MULTIPLIER: float = Field(default=1.0, gt=0.0, le=100.0)
    DQ_GAP_MEDIUM_MULTIPLIER: float = Field(default=2.0, gt=0.0, le=100.0)
    DQ_GAP_HIGH_MULTIPLIER: float = Field(default=5.0, gt=0.0, le=100.0)
    DQ_PRICE_JUMP_MIN_PCT: float = Field(default=0.5, gt=0.0, le=100.0)
    DQ_PRICE_JUMP_ATR_MULTIPLIER: float = Field(default=5.0, gt=0.0, le=1000.0)
    DQ_SPREAD_WINDOW: int = Field(default=50, ge=2, le=1000)
    DQ_MAX_OBSERVATIONS_PER_SYMBOL: int = Field(default=240, ge=10, le=5000)
    DQ_MAX_TRACKED_SYMBOLS: int = Field(default=100, ge=5, le=1000)
    DQ_EVENT_COOLDOWN_SECONDS: float = Field(default=300.0, ge=0.0, le=86400.0)
    DQ_EVENT_RETENTION_HOURS: int = Field(default=168, ge=1, le=8760)
    DQ_MAX_EVENT_QUERY_LIMIT: int = Field(default=200, ge=1, le=2000)
    DQ_QUALITY_WEIGHTS: str = (
        "mt5_connected=15,quote_available=15,quote_fresh=15,quote_valid=10,"
        "candle_integrity=15,candle_continuity=10,timestamp_valid=10,"
        "spread_available=5,feed_activity=5"
    )

    # Phase 21: persistent historical candle cache and bounded gap repair.
    # Storage is opt-out, retention is opt-in, and all repair work is capped.
    HISTORY_CACHE_ENABLED: bool = True
    HISTORY_CACHE_MAX_CANDLES_PER_SERIES: int = Field(default=20_000, ge=100, le=200_000)
    HISTORY_CACHE_MAX_TOTAL_CANDLES: int = Field(default=200_000, ge=1_000, le=2_000_000)
    HISTORY_CACHE_FRESHNESS_SECONDS: int = Field(default=60, ge=1, le=86_400)
    HISTORY_CACHE_RETENTION_DAYS: int = Field(default=0, ge=0, le=3_650)
    HISTORY_FETCH_MAX_CANDLES: int = Field(default=1_000, ge=10, le=5_000)
    HISTORY_FETCH_WAIT_SECONDS: float = Field(default=5.0, ge=0.1, le=60.0)
    HISTORY_REPAIR_MAX_CANDLES: int = Field(default=1_000, ge=10, le=5_000)
    HISTORY_REPAIR_MAX_RETRIES: int = Field(default=3, ge=0, le=10)
    HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS: int = Field(default=60, ge=0, le=86_400)
    HISTORY_REPAIR_MAX_CONCURRENT: int = Field(default=1, ge=1, le=8)
    HISTORY_REPAIR_QUEUE_MAX: int = Field(default=64, ge=1, le=1_000)
    HISTORY_GAP_SCAN_LIMIT: int = Field(default=500, ge=50, le=5_000)

    # Phase 23: market alerts and Telegram delivery. Read-only, local-first,
    # bounded, and secret-safe. Telegram is disabled by default.
    ALERTS_ENABLED: bool = True
    ALERTS_EVALUATION_ENABLED: bool = True
    ALERTS_MAX_ACTIVE: int = Field(default=500, ge=1, le=10_000)
    ALERTS_EVENT_RETENTION_DAYS: int = Field(default=30, ge=1, le=3650)
    ALERTS_NOTIFICATION_RETENTION_DAYS: int = Field(default=30, ge=1, le=3650)
    ALERTS_DISPATCH_QUEUE_MAX: int = Field(default=500, ge=10, le=10_000)
    ALERTS_EVAL_QUEUE_MAX: int = Field(default=1_000, ge=10, le=20_000)
    ALERTS_COOLDOWN_DEFAULT_SECONDS: int = Field(default=0, ge=0, le=86_400)
    ALERTS_COOLDOWN_MAX_SECONDS: int = Field(default=86_400, ge=0, le=604_800)
    ALERTS_MAX_PER_SYMBOL: int = Field(default=100, ge=1, le=5_000)
    TELEGRAM_ENABLED: bool = False
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_DEFAULT_CHAT_ID: str = ""
    TELEGRAM_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=120.0)
    TELEGRAM_MAX_RETRIES: int = Field(default=3, ge=0, le=10)
    TELEGRAM_RETRY_BASE_SECONDS: float = Field(default=1.0, gt=0, le=60.0)
    TELEGRAM_RETRY_MAX_SECONDS: float = Field(default=30.0, gt=0, le=300.0)
    TELEGRAM_RATE_LIMIT_PER_MINUTE: int = Field(default=20, ge=1, le=120)

    # Phase 24: deterministic market event intelligence (read-only, no signals).
    INTELLIGENCE_ENABLED: bool = True
    INTELLIGENCE_EVALUATION_ENABLED: bool = True
    INTELLIGENCE_DEFAULT_TIMEFRAMES: str = "M5,M15,H1,H4"
    INTELLIGENCE_MAX_TIMEFRAMES: int = Field(default=8, ge=1, le=20)
    INTELLIGENCE_MAX_LOOKBACK_CANDLES: int = Field(default=300, ge=50, le=5_000)
    INTELLIGENCE_MAX_EVENTS_PER_QUERY: int = Field(default=200, ge=1, le=2_000)
    INTELLIGENCE_EVENT_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)
    INTELLIGENCE_DEDUPE_SECONDS: int = Field(default=300, ge=0, le=86_400)
    INTELLIGENCE_SWING_LEFT: int = Field(default=3, ge=1, le=20)
    INTELLIGENCE_SWING_RIGHT: int = Field(default=3, ge=1, le=20)
    INTELLIGENCE_BOS_METHOD: str = "close"  # close|wick
    INTELLIGENCE_EQUAL_TOLERANCE_POINTS: float = Field(default=10.0, ge=0.0, le=10_000.0)
    INTELLIGENCE_FVG_MIN_POINTS: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    INTELLIGENCE_DISPLACEMENT_ATR_MULTIPLIER: float = Field(default=1.5, gt=0.0, le=20.0)
    INTELLIGENCE_SESSION_TIMEZONE: str = "UTC"
    INTELLIGENCE_MAX_ZONES_PER_SYMBOL_TF: int = Field(default=200, ge=10, le=5_000)

    DATABASE_URL: str = "sqlite:///./data/market_data.db"
    LOG_LEVEL: str = "INFO"
    LOG_DIR: str = "logs"
    WEBSOCKET_HEARTBEAT_INTERVAL: float = Field(default=30.0, gt=0)
    WEBSOCKET_STALE_TIMEOUT: float = Field(default=90.0, gt=0)
    WEBSOCKET_CHECK_ORIGIN: bool = True
    WEBSOCKET_AUTH_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0)
    WEBSOCKET_MAX_CLIENTS: int = Field(default=100, ge=1, le=10_000)
    WEBSOCKET_MAX_FRAME_BYTES: int = Field(default=65_536, ge=1, le=10_485_760)
    DISABLE_BACKGROUND: bool = False

    @field_validator("CORS_ORIGINS", "WATCHED_SYMBOLS", mode="before")
    @classmethod
    def _split_csv(cls, value: Any) -> Any:
        return _csv(value)

    @field_validator("MT5_LOGIN", mode="before")
    @classmethod
    def _empty_login(cls, value: Any) -> Any:
        if value in (None, "", "None"):
            return None
        return value

    @field_validator("LOG_LEVEL")
    @classmethod
    def _log_level(cls, value: str) -> str:
        return value.upper()

    @model_validator(mode="after")
    def _validate(self) -> "Settings":
        if not self.ALLOW_LAN_ACCESS and self.API_HOST not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("API_HOST must be loopback unless ALLOW_LAN_ACCESS=true")
        if self.MT5_MAX_RECONNECT_INTERVAL < self.MT5_RECONNECT_INTERVAL:
            raise ValueError("MT5_MAX_RECONNECT_INTERVAL must be >= MT5_RECONNECT_INTERVAL")
        if self.DEFAULT_CANDLE_LIMIT > self.MAX_CANDLE_LIMIT:
            raise ValueError("DEFAULT_CANDLE_LIMIT must be <= MAX_CANDLE_LIMIT")
        if self.CONTEXT_DEFAULT_LOOKBACK > self.CONTEXT_MAX_LOOKBACK:
            raise ValueError("CONTEXT_DEFAULT_LOOKBACK must be <= CONTEXT_MAX_LOOKBACK")
        if self.CONTEXT_TREND_SLOW_SMA <= self.CONTEXT_TREND_FAST_SMA:
            raise ValueError("CONTEXT_TREND_SLOW_SMA must be > CONTEXT_TREND_FAST_SMA")
        if self.CONTEXT_MOMENTUM_STRONG_ATR_MULTIPLIER <= self.CONTEXT_MOMENTUM_WEAK_ATR_MULTIPLIER:
            raise ValueError("CONTEXT_MOMENTUM_STRONG_ATR_MULTIPLIER must be > CONTEXT_MOMENTUM_WEAK_ATR_MULTIPLIER")
        if not (
            self.CONTEXT_VOLATILITY_VERY_LOW_ATR_PERCENT < self.CONTEXT_VOLATILITY_LOW_ATR_PERCENT
            < self.CONTEXT_VOLATILITY_HIGH_ATR_PERCENT < self.CONTEXT_VOLATILITY_VERY_HIGH_ATR_PERCENT
        ):
            raise ValueError("Volatility ATR percentage thresholds must be strictly increasing")
        if self.CONTEXT_SPREAD_ABNORMAL_RATIO <= self.CONTEXT_SPREAD_ELEVATED_RATIO:
            raise ValueError("CONTEXT_SPREAD_ABNORMAL_RATIO must be > CONTEXT_SPREAD_ELEVATED_RATIO")
        if self.CONTEXT_PRICE_POSITION_LOWER_ZONE_PERCENT >= self.CONTEXT_PRICE_POSITION_UPPER_ZONE_PERCENT:
            raise ValueError("CONTEXT_PRICE_POSITION_LOWER_ZONE_PERCENT must be < CONTEXT_PRICE_POSITION_UPPER_ZONE_PERCENT")
        if not (
            self.CONTEXT_DATA_QUALITY_MIN_SCORE <= self.CONTEXT_DATA_QUALITY_GOOD_SCORE
            <= self.CONTEXT_DATA_QUALITY_EXCELLENT_SCORE
        ):
            raise ValueError("Data-quality score thresholds must be non-decreasing")
        if not self.SNAPSHOT_DEFAULT_TIMEFRAMES.strip(","):
            raise ValueError("SNAPSHOT_DEFAULT_TIMEFRAMES must not be empty")
        if self.SNAPSHOT_DEFAULT_LIMIT > self.SNAPSHOT_MAX_LIMIT:
            raise ValueError("SNAPSHOT_DEFAULT_LIMIT must be <= SNAPSHOT_MAX_LIMIT")
        if self.SNAPSHOT_MAX_LIMIT > self.MAX_CANDLE_LIMIT:
            raise ValueError("SNAPSHOT_MAX_LIMIT must be <= MAX_CANDLE_LIMIT")
        if self.SNAPSHOT_MAX_CANDLES_PER_TIMEFRAME > self.SNAPSHOT_MAX_LIMIT:
            raise ValueError("SNAPSHOT_MAX_CANDLES_PER_TIMEFRAME must be <= SNAPSHOT_MAX_LIMIT")
        if self.SNAPSHOT_SYNC_TIGHT_SECONDS > self.SNAPSHOT_ACCEPTABLE_SYNC_SECONDS:
            raise ValueError("SNAPSHOT_SYNC_TIGHT_SECONDS must be <= SNAPSHOT_ACCEPTABLE_SYNC_SECONDS")
        if self.SNAPSHOT_CANDLE_FRESH_CURRENT_MULTIPLIER > self.SNAPSHOT_CANDLE_FRESH_STALE_MULTIPLIER:
            raise ValueError("Candle freshness multipliers must be non-decreasing")
        if self.SNAPSHOT_MIN_ALIGNED_TIMEFRAMES > self.SNAPSHOT_MAX_TIMEFRAMES:
            raise ValueError("SNAPSHOT_MIN_ALIGNED_TIMEFRAMES must be <= SNAPSHOT_MAX_TIMEFRAMES")
        if self.DQ_DEFAULT_TIMEFRAME not in {
            "M1", "M2", "M3", "M4", "M5", "M6", "M10", "M12", "M15", "M20", "M30",
            "H1", "H2", "H3", "H4", "H6", "H8", "H12", "D1", "W1", "MN1",
        }:
            raise ValueError("DQ_DEFAULT_TIMEFRAME is not a supported MT5 timeframe")
        if self.DQ_MAX_LOOKBACK > self.CONTEXT_MAX_LOOKBACK:
            raise ValueError("DQ_MAX_LOOKBACK must be <= CONTEXT_MAX_LOOKBACK")
        _parse_freshness_profiles(self.DQ_FRESHNESS_PROFILES)
        _parse_hour_windows(self.DQ_ACTIVE_UTC_WINDOWS)
        _parse_quality_weights(self.DQ_QUALITY_WEIGHTS)
        if not (
            self.DQ_GAP_LOW_MULTIPLIER < self.DQ_GAP_MEDIUM_MULTIPLIER
            < self.DQ_GAP_HIGH_MULTIPLIER
        ):
            raise ValueError("Candle gap severity multipliers must be strictly increasing")
        if self.DQ_QUIET_FRESHNESS_MULTIPLIER > self.DQ_WEEKEND_FRESHNESS_MULTIPLIER:
            raise ValueError("DQ_QUIET_FRESHNESS_MULTIPLIER must be <= DQ_WEEKEND_FRESHNESS_MULTIPLIER")
        if self.HISTORY_FETCH_MAX_CANDLES > self.MAX_CANDLE_LIMIT:
            raise ValueError("HISTORY_FETCH_MAX_CANDLES must be <= MAX_CANDLE_LIMIT")
        if self.HISTORY_REPAIR_MAX_CANDLES > self.HISTORY_FETCH_MAX_CANDLES:
            raise ValueError("HISTORY_REPAIR_MAX_CANDLES must be <= HISTORY_FETCH_MAX_CANDLES")
        if self.HISTORY_CACHE_MAX_CANDLES_PER_SERIES > self.HISTORY_CACHE_MAX_TOTAL_CANDLES:
            raise ValueError(
                "HISTORY_CACHE_MAX_CANDLES_PER_SERIES must be <= HISTORY_CACHE_MAX_TOTAL_CANDLES"
            )
        if self.HISTORY_REPAIR_MAX_CONCURRENT > self.HISTORY_REPAIR_QUEUE_MAX:
            raise ValueError("HISTORY_REPAIR_MAX_CONCURRENT must be <= HISTORY_REPAIR_QUEUE_MAX")
        if self.TELEGRAM_RETRY_MAX_SECONDS < self.TELEGRAM_RETRY_BASE_SECONDS:
            raise ValueError("TELEGRAM_RETRY_MAX_SECONDS must be >= TELEGRAM_RETRY_BASE_SECONDS")
        if self.ALERTS_COOLDOWN_DEFAULT_SECONDS > self.ALERTS_COOLDOWN_MAX_SECONDS:
            raise ValueError("ALERTS_COOLDOWN_DEFAULT_SECONDS must be <= ALERTS_COOLDOWN_MAX_SECONDS")
        if self.INTELLIGENCE_BOS_METHOD not in {"close", "wick"}:
            raise ValueError("INTELLIGENCE_BOS_METHOD must be close or wick")
        if self.MT5_SERVER_TIMEZONE and self.MT5_SERVER_UTC_OFFSET_MINUTES is not None:
            raise ValueError(
                "Set only one of MT5_SERVER_TIMEZONE or MT5_SERVER_UTC_OFFSET_MINUTES"
            )
        if not self.DATABASE_URL.startswith("sqlite:"):
            raise ValueError("Only SQLite DATABASE_URL values are supported")
        if self.APP_ENV.lower() == "production":
            if not self.API_KEY or self.API_KEY.startswith("CHANGE_ME"):
                raise ValueError("API_KEY must be set to a random secret in production")
            if len(self.API_KEY) < 16:
                raise ValueError("API_KEY must be at least 16 characters in production")
            if self.API_KEY_PREVIOUS.startswith("CHANGE_ME"):
                raise ValueError("API_KEY_PREVIOUS must be empty or a real secret")
        return self

    @property
    def api_keys(self) -> tuple[str, ...]:
        """Current and previous keys; used for zero-downtime rotation."""
        keys = [self.API_KEY]
        if self.API_KEY_PREVIOUS and self.API_KEY_PREVIOUS != self.API_KEY:
            keys.append(self.API_KEY_PREVIOUS)
        return tuple(key for key in keys if key)

    @property
    def database_path(self) -> Path:
        prefix = "sqlite:///"
        if not self.DATABASE_URL.startswith(prefix):
            return PROJECT_ROOT / "data" / "market_data.db"
        raw = self.DATABASE_URL[len(prefix) :]
        path = Path(raw)
        return path if path.is_absolute() else PROJECT_ROOT / path

    @property
    def log_directory(self) -> Path:
        path = Path(self.LOG_DIR)
        return path if path.is_absolute() else PROJECT_ROOT / path

    @property
    def freshness_profiles(self) -> dict[str, tuple[float, float]]:
        return _parse_freshness_profiles(self.DQ_FRESHNESS_PROFILES)

    @property
    def active_utc_windows(self) -> list[tuple[int, int]]:
        return _parse_hour_windows(self.DQ_ACTIVE_UTC_WINDOWS)

    @property
    def quality_weights(self) -> dict[str, float]:
        return _parse_quality_weights(self.DQ_QUALITY_WEIGHTS)

    def public_summary(self) -> dict[str, Any]:
        """Safe settings snapshot (never includes credentials or API keys)."""
        return {
            "app_name": self.APP_NAME,
            "app_env": self.APP_ENV,
            "app_version": self.APP_VERSION,
            "api_host": self.API_HOST,
            "api_port": self.API_PORT,
            "local_domain": self.LOCAL_DOMAIN,
            "enable_caddy": self.ENABLE_CADDY,
            "market_poll_interval": self.MARKET_POLL_INTERVAL,
            "history_cache_enabled": self.HISTORY_CACHE_ENABLED,
            "history_cache_retention_days": self.HISTORY_CACHE_RETENTION_DAYS,
            "watched_symbols": self.WATCHED_SYMBOLS,
            "mt5_server_timezone": self.MT5_SERVER_TIMEZONE or None,
            "mt5_server_utc_offset_minutes": self.MT5_SERVER_UTC_OFFSET_MINUTES,
            "alerts_enabled": self.ALERTS_ENABLED,
            "alerts_evaluation_enabled": self.ALERTS_EVALUATION_ENABLED,
            "telegram_enabled": self.TELEGRAM_ENABLED,
            "telegram_configured": bool(self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_DEFAULT_CHAT_ID),
            "intelligence_enabled": self.INTELLIGENCE_ENABLED,
            "intelligence_evaluation_enabled": self.INTELLIGENCE_EVALUATION_ENABLED,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(**dict(os.environ))
