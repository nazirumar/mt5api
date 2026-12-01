# Phase 23 — Market Alerts & Telegram Integration

## Objective

Phase 23 adds a lightweight, local-first, **read-only** market alert and notification layer on top of the existing Nazbeen MT5 Market Data API. It reuses the shared `MarketCollector`/quote-candle pipeline, existing SQLite database, existing REST/WebSocket patterns, and existing auth. It does **not** add trading, signal generation, or a second MT5 polling loop.

## Non-goals / safety

- **Not trading signals**: alerts are descriptive rule triggers only.
- **No trade actions**: no order placement/modification/close.
- **No fabricated data**: evaluations use real collected MT5 data already flowing through the API.
- **No secrets exposed**: Telegram bot token/chat config is never returned by APIs/logs/test responses.
- **No public exposure by default**: service remains local-first (`127.0.0.1` / `mt5.nazbeen.test`).
- **No background duplication**: alert evaluation hooks into existing collector events.

## Architecture

- **`AlertEngine`** (`app/alerts/engine.py`): loads persisted alerts, evaluates quote/candle/feed events, applies dedupe/cooldown/one-shot lifecycle, persists alert events and runtime state.
- **Conditions** (`app/alerts/conditions.py`): deterministic evaluators for price, spread, candle, EMA crossover, ATR threshold.
- **`TelegramClient`** (`app/alerts/telegram.py`): httpx-based Bot API adapter with timeout, retries, 429 handling, rate limiting, and sanitized errors.
- **`NotificationDispatcher`** (`app/alerts/dispatcher.py`): bounded async delivery queue, delivery attempts/history, internal WS notification publishing.
- **Persistence**: additive SQLAlchemy models/tables `alerts`, `alert_events`, `notification_deliveries`; schema marker `2026-12-01-alerts-v1`.

## Alert types

Implemented:

- `price_above`, `price_below`, `price_crossing`
- `spread_above`
- `candle_close`, `candle_body_size`, `candle_range`, `candle_direction`
- `data_stale`, `data_recovered`, `symbol_unavailable`
- `ema_crossover`, `atr_threshold` (optional technical, deterministic)

Implemented as best-effort/minimal where data is available:

- `price_approaching` (distance in price/percent/points; pip mode best-effort from symbol digits/point)
- `spread_spike` (EWMA baseline multiplier)
- `quality_degraded` (uses quote `quality_score` if present; otherwise no fabricated trigger)

## REST API

All endpoints require existing API key auth.

- `POST /api/v1/alerts` - create alert
- `GET /api/v1/alerts` - list alerts (`symbol`, `status`, `enabled`, `alert_type`, `limit`, `offset`)
- `GET /api/v1/alerts/{id}` - get alert
- `PATCH /api/v1/alerts/{id}` - update alert
- `DELETE /api/v1/alerts/{id}` - delete alert
- `POST /api/v1/alerts/{id}/enable`
- `POST /api/v1/alerts/{id}/disable`
- `GET /api/v1/alerts/events` - alert event history
- `GET /api/v1/alerts/events/{id}` - event detail
- `GET /api/v1/alerts/health` - engine/telegram/dispatcher diagnostics
- `GET /api/v1/notifications/status`
- `GET /api/v1/notifications/history`
- `POST /api/v1/notifications/test` - send safe test Telegram message

## WebSocket

Additive opt-in actions:

- `subscribe_alerts` -> `alerts_subscribed`
- `unsubscribe_alerts` -> `alerts_unsubscribed`

Additive event types published to alert subscribers:

- `alert.triggered`
- `notification.sent`
- `notification.failed`

Existing WS actions/types remain unchanged.

## Configuration

Add to `.env` (no secrets committed):

```dotenv
ALERTS_ENABLED=true
ALERTS_EVALUATION_ENABLED=true
ALERTS_MAX_ACTIVE=500
ALERTS_EVENT_RETENTION_DAYS=30
ALERTS_NOTIFICATION_RETENTION_DAYS=30
ALERTS_DISPATCH_QUEUE_MAX=500
ALERTS_COOLDOWN_DEFAULT_SECONDS=0
ALERTS_COOLDOWN_MAX_SECONDS=86400
ALERTS_MAX_PER_SYMBOL=100

TELEGRAM_ENABLED=false
TELEGRAM_BOT_TOKEN=
TELEGRAM_DEFAULT_CHAT_ID=
TELEGRAM_TIMEOUT_SECONDS=10
TELEGRAM_MAX_RETRIES=3
TELEGRAM_RETRY_BASE_SECONDS=1
TELEGRAM_RETRY_MAX_SECONDS=30
TELEGRAM_RATE_LIMIT_PER_MINUTE=20
```

## Telegram setup

1. Create bot with BotFather and copy token.
2. Get chat ID for target user/group/channel.
3. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_DEFAULT_CHAT_ID` in local `.env`.
4. Set `TELEGRAM_ENABLED=true`.
5. Restart API and call `POST /api/v1/notifications/test`.

If disabled or misconfigured, alert events are still persisted; Telegram delivery is skipped/failed safely with sanitized errors.

## Dedupe, cooldown, lifecycle

- **Dedupe**: in-memory recent dedupe keys plus persisted `alert_events.dedupe_key` unique index.
- **Cooldown**: `cooldown_seconds` suppresses repeated triggers within window.
- **One-shot/repeating**: default behavior disables one-shot alerts after trigger when cooldown is zero; cooldown/repeating configs keep alert active.
- **Expiration**: `expires_at` marks alert expired/disabled when observed.
- **Restart**: alert definitions/runtime state loaded from SQLite on startup; dedupe is best-effort across restart via persisted event dedupe key.

## Security / access control

- Uses existing `require_api_key` for all Phase 23 REST endpoints.
- WebSocket alert subscriptions require existing WS auth flow.
- **Phase 22 not present**: there is no per-client ownership/role model. Any authenticated API key can manage alerts. This limitation is documented honestly; do not expose API publicly.

## Limitations

- No live MT5 or live Telegram validation in this implementation run unless explicitly stated in completion report.
- Feed reliability alert types are event-driven from available quote/feed signals; they do not create synthetic market data.
- Indicator alerts use recent completed candles from history/cache when available; insufficient history means no trigger.
- Telegram delivery is at-least-once best effort; dedupe prevents obvious repeat triggers but external Telegram duplication is still theoretically possible.

## Troubleshooting

- **422 validation**: check `alert_type`, required condition fields, symbol, timeframe for candle/indicator alerts.
- **404 symbol not found**: symbol must exist in MT5 symbol service.
- **Telegram skipped**: check `TELEGRAM_ENABLED` and token/chat configuration.
- **No triggers**: confirm `ALERTS_ENABLED`, `ALERTS_EVALUATION_ENABLED`, alert is `ACTIVE`, symbol subscribed/flowing through collector, and condition is satisfied.
- **No live delivery**: inspect `GET /api/v1/alerts/health`, `/api/v1/notifications/status`, `/api/v1/notifications/history`. Errors are sanitized.
