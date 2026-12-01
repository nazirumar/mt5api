# Phase 23 Implementation Plan — Market Alerts & Telegram Integration

## 1. Status and scope

- **Repository**: `C:\Users\Nazbeen\Documents\Nazbeen MT5 Market Data API`
- **Branch**: `main`, HEAD `3d4d7f6 Add market context and multi-timeframe snapshot engines`
- **Working tree**: Phase 20 and Phase 21 are implemented but uncommitted. Phase 23 must be additive and must not regress or discard existing uncommitted work.
- **Phase 22**: not implemented. No client registry, no role model, no per-client permissions, no `ApiClient` model/table. Phase 23 must integrate with the current shared API-key auth and document the Phase 22 limitation.

Phase 23 adds a local-first, read-only Market Alert Engine and Telegram notification delivery. It must not place or modify trades, must not invent market data, must not expose secrets, and must not create a second MT5 polling loop.

## 2. Repository audit (verified)

### 2.1 App entry points and lifecycle

| Area | File | Key facts |
|---|---|---|
| App factory | `app/main.py:63` | `create_app(settings=None)` builds all services in `lifespan`, sets `app.state.context`, mounts middleware/handlers/routers, exposes module-level `app = create_app()` at `:330`. |
| Lifespan order | `app/main.py:67-179` | `create_database` → services → `AppContext` → MT5 `initialize_async()` (best-effort, startup continues on failure) → seed reliability connection state → if not `DISABLE_BACKGROUND`: `history.start()`, `collector.start()`, `monitor.start()`; shutdown stops monitor/collector/history, shuts down MT5 in thread, records event, disposes engine. |
| Background rule | `app/main.py:139-170` | `DISABLE_BACKGROUND` suppresses only long-running loops. MT5 init still happens. Phase 23 alert/notification loops must follow the same rule. |
| Deployment | `scripts/start_api.ps1:54` | Runs `python -m uvicorn app.main:app ...` bound to local host/port. |

### 2.2 API router, envelope, errors

| Area | File | Key facts |
|---|---|---|
| Router | `app/api/router.py:20-35` | `api_router = APIRouter(prefix="/api/v1")`; includes health/connection/symbols/quotes/market/snapshot/candles/history/ticks/account/reliability. `websocket_router` mounted separately at root. |
| Envelope | `app/api/__init__.py:10-15`, `app/schemas/common.py:12-15` | `ok(data, **meta)` returns `{"success":true,"data":...,"meta":...}` and auto-injects `request_id`. `APIResponse[T]` generic exists. |
| Errors | `app/main.py:242-287`, `app/core/exceptions.py` | Domain `ServiceError` subclasses map to status/code/message/details; validation 422; HTTPException detail preserved; generic 500 logged server-side only. |
| Conventions | existing route modules | Handlers are `async`, use `Request`, `get_context(request)`, `Annotated` query bounds, `asyncio.to_thread` for sync work, `HistoryLimiter` for expensive reads. |

### 2.3 Authentication and security

| Area | File | Key facts |
|---|---|---|
| Key validation | `app/core/security.py:13-22` | Constant-time `hmac.compare_digest` against `settings.api_keys` (current + optional previous). Header name from `settings.API_KEY_HEADER`, default `X-API-Key`. |
| REST dependency | `app/dependencies.py:44-52` | `require_api_key` raises 401 with `{"code":"UNAUTHORIZED","message":"Valid API key required"}` and `WWW-Authenticate: ApiKey`. |
| Client identifier | `app/core/security.py:25-31` | Non-secret pseudonym: `key:<sha256[:16]>` or `host:<ip>`. Used for rate limiting/repair attribution, not authorization. |
| Public endpoints | `app/main.py:289`, `app/api/health.py` | `/`, `/api/v1/health`, `/api/v1/status`, docs/openapi are public. `/status` is sanitized and exposes only `settings.public_summary()`. |
| No Phase 22 | repo-wide | No client registry, permissions, roles, or per-client ownership tables. All valid API keys have identical access. |

### 2.4 WebSocket

| Area | File | Key facts |
|---|---|---|
| Endpoint | `app/api/websocket.py:134-398` | `WS /ws/market`; origin check, key query/header or first-message auth, auth timeout, frame cap, queue sender task. |
| Actions | `app/api/websocket.py:20-28` | `subscribe`, `unsubscribe`, `subscribe_candles`, `unsubscribe_candles`, `subscribe_reliability`, `unsubscribe_reliability`, `ping`. |
| Server events | `websocket.py`, `market_collector.py`, `reliability/engine.py` | `auth_required`, `authenticated`, `welcome`, `error`, `heartbeat`, `pong`, `subscribed/unsubscribed`, `subscribed_candles/unsubscribed_candles`, `reliability_subscribed/unsubscribed`, `quote`, `candle`, `connection`, `reliability_event`. |
| Registry | `app/services/subscription_manager.py` | Per-client queue max 64, drop-oldest on full, stale timeout cleanup, max clients, publish/publish_candle/publish_all/publish_reliability. Ephemeral integer `client_id` is not authorization. |
| Contract constraints | tests/readme/examples | Preserve action/type names, welcome shape, additive error fields, 1008/1009/1013 closes, first-message auth, and reliability opt-in semantics. |

### 2.5 Data flow and reusable components

| Component | File | Reuse for Phase 23 |
|---|---|---|
| MT5 serialized access | `app/mt5/connection.py` | All MT5 calls already serialized through `call()`/RLock. Alert engine must not add direct MT5 polling. |
| Shared collector | `app/services/market_collector.py` | Single polling loop: `_poll_quotes()` updates cache, records reliability quote, publishes WS `quote`; `_poll_candles()` emits completed candle events, stores stream candle in history, publishes WS `candle`. Maintenance tick every 60 polls cleans stale WS clients and runs `reliability_engine.evaluate()`. |
| Quote shape | `app/mt5/quotes.py` | Normalized quote dict includes symbol, status, bid/ask/last/mid/spread, spread_points/spread_pips (when computable), timestamps, freshness, market_available. |
| Candle shape | `app/services/data_validator.py:17-61`, `app/mt5/candles.py` | Normalized candles have `time`, `epoch`, `open/high/low/close`, `tick_volume`, `real_volume`, `spread`, `completed`. Completed is based on epoch + timeframe duration. |
| Symbol metadata | `app/mt5/symbols.py`, `app/database/models.py:33-41` | `SymbolService` validates broker-native symbols; metadata has digits/point/category/currency/contract info. Do not silently replace invalid symbols. |
| Reliability | `app/reliability/*` | Tracker/engine already detect connection, stale/recovered, quality degraded/recovered, candle problems; events persisted as `service_events` and optionally published as `reliability_event`. |
| History | `app/history/service.py` | Bounded cache-first retrieval and stream ingestion. Technical alerts can read closed candles through existing history/candle services. |
| Database | `app/database/session.py`, `models.py`, `migrations.py`, `repositories.py` | SQLite additive schema via `Base.metadata.create_all()` and idempotent migration helpers. Service events are best-effort and never break API. |

### 2.6 Configuration, tests, and dependencies

| Area | File | Key facts |
|---|---|---|
| Settings | `app/config.py` | Pydantic `BaseModel` with `Field`, `field_validator`, single `model_validator(mode="after")`, derived properties, and `public_summary()` whitelist. `model_dump()` used in tests for validation mutation. |
| Env example | `.env.example` | Grouped by phase, documented defaults, no secrets. |
| Tests | `tests/conftest.py` | `FakeMT5`, settings with `APP_ENV=test`, `API_KEY=test-api-key`, `DISABLE_BACKGROUND=True`, temp SQLite/log dirs. FastAPI `TestClient` used; Starlette/httpx deprecation warning already present. |
| Existing suites | `tests/` | Security, hardening, websocket, phase 17/18/19/20/21, candle/symbol/config tests. |
| HTTP client | `.venv` / `requirements.txt` | `httpx==0.28.1` installed, supports `Client` and `AsyncClient`. `requests`/`aiohttp` not installed. Telegram will reuse `httpx`. |

## 3. Reusable components

- **MarketCollector** as the only market event source: quote polls, completed candle emissions, connection events.
- **SubscriptionManager.publish_all / publish_reliability-style fanout** pattern for bounded WS delivery (new alert events will use dedicated event types and authorization-aware filtering where needed).
- **`record_event` and SQLite session_factory** for best-effort diagnostics and persistent event records.
- **`HistoryLimiter`-style bounded async guards** and `asyncio.to_thread` for sync DB/MT5 work.
- **`SymbolService` / symbol metadata** for broker-native validation and point/pip conversion.
- **ReliabilityTracker/Engine** as feed-health signal source; do not duplicate health detection.
- **`httpx`** for Telegram Bot API calls with timeout/backoff.

## 4. Missing components

- Persistent alert models/tables and additive migration/version marker.
- Alert configuration schemas and strict condition validation.
- Alert evaluation engine with per-alert state, dedupe, cooldowns, one-shot/repeating/expiry behavior.
- Notification dispatcher with bounded queue, retries, delivery records, and Telegram channel adapter.
- REST endpoints for alert CRUD/lifecycle/events/health and notification status/history/test.
- WebSocket alert/notification event types and subscription/authorization rules.
- Settings for alert/telegram subsystem and `.env.example` docs.
- Tests and documentation.

## 5. Proposed database design

Additive SQLAlchemy models in `app/database/models.py`, following existing typed declarative style. New schema version marker in `app/database/migrations.py`, e.g. `2026-12-01-alerts-v1`, applied idempotently by a new `ensure_alerts_schema()` called from `create_database()` after existing schema setup.

### 5.1 `alerts`

Purpose: persistent alert definitions.

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | UUID string. |
| `client_id` | `String(64) nullable` | Owner identifier when available; with current shared-key auth store a non-secret creator key hash/label or null and document limitation. Never store raw API key. |
| `name` | `String(120)` | User label; escaped/sanitized on render. |
| `symbol` | `String(64)` indexed | Broker-native validated symbol. |
| `alert_type` | `String(40)` indexed | Enum-like validated string. |
| `timeframe` | `String(8) nullable` | Required for candle/indicator alerts. |
| `condition_config` | `JSON` | Strictly validated schema per alert type. |
| `notification_channels` | `JSON` | Default `["telegram","internal"]` or subset. |
| `enabled` | `Boolean` default true | Administrative toggle. |
| `status` | `String(24)` indexed | `ACTIVE`, `PAUSED`, `TRIGGERED`, `EXPIRED`, `ERROR`. |
| `cooldown_seconds` | `Integer` default 0 | Bounded. |
| `expires_at` | `DateTime nullable` | UTC. |
| `created_at` / `updated_at` | `DateTime default=_now` | UTC. |
| `last_triggered_at` | `DateTime nullable` | UTC. |
| `last_triggered_value` | `JSON nullable` | Small sanitized snapshot. |
| `last_evaluated_at` | `DateTime nullable` | Diagnostic. |
| `runtime_state` | `JSON nullable` | Small dedupe state: last side/crossover state, last candle epoch handled, last spread baseline, last feed condition active. Prevents restart re-trigger storms. |

Indexes: `(symbol, alert_type, enabled)`, `(status, enabled)`, `(updated_at)`. No secrets.

### 5.2 `alert_events`

Purpose: immutable record of detected alert conditions, even if delivery fails.

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | Event UUID. |
| `alert_id` | `String(36)` indexed | Logical FK; no DB FK constraint required, but keep consistent style. |
| `client_id` | `String(64) nullable` indexed | For authorization filtering. |
| `event_type` | `String(40)` | e.g. `alert.triggered`, `feed.health_changed`. |
| `symbol` | `String(64)` indexed | |
| `timeframe` | `String(8) nullable` | |
| `severity` | `String(16)` | INFO/WARNING/CRITICAL style. |
| `triggered_at` | `DateTime` indexed | UTC. |
| `dedupe_key` | `String(160)` unique nullable | Prevents duplicate event persistence/delivery for unchanged condition. |
| `payload` | `JSON` | Sanitized event details; no secrets/account data. |
| `delivery_status` | `String(24)` | `PENDING`, `PARTIAL`, `DELIVERED`, `FAILED`, `SKIPPED`. |

Indexes: `(alert_id, triggered_at)`, `(event_type, triggered_at)`, `(symbol, triggered_at)`.

### 5.3 `notification_deliveries`

Purpose: per-channel delivery attempts/results.

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `event_id` | `String(36)` indexed | Alert event id. |
| `channel` | `String(24)` indexed | `telegram`, `internal`. |
| `status` | `String(24)` indexed | `PENDING`, `SENT`, `FAILED`, `RETRYING`, `SKIPPED`. |
| `target` | `String(128) nullable` | Sanitized target label; never token, never full secret URL. For Telegram store chat id masked/hash or last4 policy as configured. |
| `attempts` | `Integer` default 0 | |
| `last_attempt_at` | `DateTime nullable` | |
| `delivered_at` | `DateTime nullable` | |
| `error` | `Text nullable` | Sanitized error class/message; no token. |
| `response_meta` | `JSON nullable` | Sanitized metadata, e.g. Telegram message_id. |

Indexes: `(status, last_attempt_at)`, `(channel, status)`, `(event_id, channel)`.

### 5.4 Migration strategy

- Keep `Base.metadata.create_all()` as the additive create mechanism.
- Add `ALERTS_SCHEMA_VERSION = "2026-12-01-alerts-v1"` and `ensure_alerts_schema(engine)` in `app/database/migrations.py` or a parallel additive migration helper following existing pattern.
- Call it from `create_database()` and return `alerts_schema` in database dict; log/apply marker in `schema_migrations`.
- Migration must be idempotent and preserve existing data.
- No destructive table rewrites; no Alembic.

## 6. Event detection architecture

### 6.1 Core principle

Reuse the existing shared `MarketCollector`. Do not create another MT5 polling loop. The alert engine will consume collector observations and reliability transitions.

### 6.2 New module layout

```text
app/alerts/
  __init__.py
  models.py          # optional domain enums/helpers, not DB models
  repository.py      # SQLite CRUD/event/delivery helpers
  schemas.py         # internal validated config/state helpers if needed
  engine.py          # AlertEngine evaluation/orchestration
  conditions.py      # pure condition evaluators
  dispatcher.py      # notification queue/worker/dispatcher
  telegram.py        # Telegram client adapter
app/api/alerts.py
app/api/notifications.py
app/schemas/alerts.py
app/schemas/notifications.py
```

Names may be adjusted to match existing conventions, but responsibilities must remain separated.

### 6.3 Integration points

- `AppContext` gains additive fields: `alert_repository`/service, `alert_engine`, `notification_dispatcher` (exact names decided during implementation).
- `main.py` constructs them after DB/cache/services exist. `DISABLE_BACKGROUND` suppresses alert evaluation workers/dispatch workers like other loops.
- `MarketCollector._poll_quotes()` calls `alert_engine.on_quotes(quotes, polled_at)` after cache/reliability record/publish. Call must be best-effort and non-blocking to the feed.
- `MarketCollector._poll_candles()` calls `alert_engine.on_candle(symbol, timeframe, candle)` for completed candles after dedupe/history/store. Only completed candles.
- `MarketCollector.on_connection_event()` / reliability engine transition hooks call `alert_engine.on_feed_event(...)` or alert engine subscribes through explicit method calls from existing reliability transitions. Avoid duplicating reliability detection.
- Alert evaluation uses in-memory indexes by symbol/timeframe loaded from DB and refreshed on CRUD. Evaluation work that touches DB or heavy compute runs via `asyncio.to_thread` or a bounded background worker queue.

### 6.4 Evaluation model

- Maintain per-alert runtime state in memory and persist compact state in `alerts.runtime_state` after meaningful transitions.
- Group active alerts by symbol and by `(symbol,timeframe)` for candle/indicator rules.
- Evaluate on relevant events only:
  - Price alerts: quote updates for symbol.
  - Spread alerts: quote updates for symbol.
  - Candle alerts: completed candle events for symbol/timeframe.
  - Technical alerts: completed candle events; compute indicators from bounded recent history through history service/candle service cache.
  - Feed alerts: reliability/connection transitions, not every poll.
- Use bounded in-process queues (`asyncio.Queue(maxsize=...)`) for evaluation/dispatch; drop or coalesce low-priority diagnostics only with explicit logging/metrics, never silently drop persisted alert events.

### 6.5 Condition semantics

- **Crossing**: requires previous valid value and current valid value on opposite sides or crossing through target; store last side (`above/below/unknown`) in runtime state; do not fire repeatedly while remaining on same side.
- **Approaching**: configurable distance/percentage/pips/points; fires when entering approaching zone and not already in triggered cooldown/same-side dedupe state.
- **Candle closed**: only `completed == true` candles, dedupe by symbol/timeframe/epoch/alert.
- **Forming candle exclusion**: never trigger close/body/range/direction alerts on `completed == false`.
- **Spread thresholds**: support points/pips; use symbol metadata `digits/point`; do not assume FX 5-digit normalization for metals/indices/crypto.
- **Feed alerts**: trigger on transitions and recovery transitions; suppress repeats while condition active.
- **Technical alerts**: default closed candles; configurable periods; EMA crossover compares previous/current EMA relation.

### 6.6 State transitions

Allowed transitions:

- `ACTIVE -> TRIGGERED` (one-shot trigger or trigger record; repeating alerts may return to `ACTIVE` depending on cooldown model)
- `ACTIVE -> PAUSED` / `PAUSED -> ACTIVE`
- `ACTIVE|PAUSED|TRIGGERED|ERROR -> EXPIRED`
- `ACTIVE -> ERROR` on invalid config/runtime evaluation error; error is surfaced and alert can be updated/re-enabled
- `TRIGGERED -> ACTIVE` for repeating alerts after trigger handling when cooldown/next evaluation allows

Persist transitions and include timestamps/reason in event payload. Do not auto-trigger all active alerts on startup; load runtime state and initialize baselines from current market snapshot without emitting historical false positives.

## 7. Telegram delivery architecture

### 7.1 Configuration

Add settings in `app/config.py` and `.env.example`:

```env
TELEGRAM_ENABLED=false
TELEGRAM_BOT_TOKEN=
TELEGRAM_DEFAULT_CHAT_ID=
TELEGRAM_TIMEOUT_SECONDS=10
TELEGRAM_MAX_RETRIES=3
TELEGRAM_RETRY_BASE_SECONDS=1
TELEGRAM_RETRY_MAX_SECONDS=30
TELEGRAM_RATE_LIMIT_PER_MINUTE=20
ALERTS_ENABLED=true
ALERTS_EVALUATION_ENABLED=true
ALERTS_MAX_ACTIVE=500
ALERTS_EVENT_RETENTION_DAYS=30
ALERTS_NOTIFICATION_RETENTION_DAYS=30
ALERTS_DISPATCH_QUEUE_MAX=500
ALERTS_EVAL_QUEUE_MAX=1000
```

Exact names may be refined, but must be documented, validated, safe by default, and included in `public_summary()` only as non-secret booleans/counts if useful. Never expose token/chat secrets.

### 7.2 Transport

- Reuse `httpx==0.28.1`.
- Implement `TelegramClient` with async `send_message`, `get_me`/test connection, timeout, bounded exponential backoff, and rate limiting.
- Run sends in background dispatcher worker; never in FastAPI request path except awaiting a small enqueue/validation response.
- Sanitize logged exceptions; never log bot token or full URL containing token. Build URL inside client and redact in errors.

### 7.3 Message formatting

- Plain text or safely escaped Telegram MarkdownV2/HTML; prefer plain text or carefully escaped text to avoid injection/format breakage.
- Escape user-provided alert names and symbol strings before formatting.
- Include required fields for market/candle/feed alerts. No private account info.
- Add stable footer: `Source: Nazbeen MT5 Market Data API`.

### 7.4 Delivery flow

1. Alert engine detects event.
2. Persist `alert_events` row first.
3. Create `notification_deliveries` rows per channel.
4. Enqueue delivery IDs/payload refs in bounded dispatcher queue.
5. Dispatcher sends Telegram/internal notifications independently.
6. Update delivery row status/attempts/error.
7. Update event delivery_status aggregate.

Telegram unavailable => event remains persisted, delivery marked failed/retrying/skipped according to policy; market collection and evaluation continue.

## 8. API design

All new endpoints require API key via existing dependency/router pattern. Because Phase 22 is absent, there is no per-client permission model; document this limitation. Admin/global Telegram config mutation will not be exposed to ordinary clients; configuration is env-file/local only in this phase.

### 8.1 Alerts

- `GET /api/v1/alerts` — list with filters (`symbol`, `status`, `enabled`, `alert_type`, limit/offset bounded).
- `POST /api/v1/alerts` — create.
- `GET /api/v1/alerts/{alert_id}` — details.
- `PATCH /api/v1/alerts/{alert_id}` — partial update with strict validation.
- `DELETE /api/v1/alerts/{alert_id}` — delete or soft-delete; document chosen behavior.
- `POST /api/v1/alerts/{alert_id}/enable`
- `POST /api/v1/alerts/{alert_id}/disable`

### 8.2 Alert events / health

- `GET /api/v1/alerts/events` — bounded event history.
- `GET /api/v1/alerts/events/{event_id}` — event detail.
- `GET /api/v1/alerts/health` — engine/queue/delivery summary.

### 8.3 Notifications

- `GET /api/v1/notifications/status` — Telegram enabled/configured/last success/failure counts, no token.
- `GET /api/v1/notifications/history` — bounded delivery history.
- `POST /api/v1/notifications/test` — sends test message to configured default chat or explicitly allowed safe target policy; if accepting chat_id input, validate strictly and do not persist secrets. Prefer default configured chat only unless a safe design is clear.

### 8.4 CORS / methods

`app/main.py` currently sets `allow_methods=["GET", "OPTIONS"]` while existing code includes `POST /api/v1/history/repair`. Phase 23 adds POST/PATCH/DELETE. The safest additive change is `allow_methods=["GET","POST","PATCH","DELETE","OPTIONS"]` (or include PUT only if used) while keeping allowed origins/headers/credentials behavior unchanged. This must be covered by tests.

## 9. WebSocket integration

Additive event types, preserving existing ones:

- `alert.triggered`
- `alert.updated`
- `alert.disabled`
- `notification.sent`
- `notification.failed`
- `feed.health_changed` (only if not already represented; existing `connection` and `reliability_event` exist, so map carefully and avoid duplicate/confusing semantics)

Implementation options:

1. **Preferred additive**: extend `SubscriptionManager` with alert subscription flags/sets and `publish_alert` / `publish_notification` methods; extend websocket actions `subscribe_alerts` / `unsubscribe_alerts` (or include alert subscriptions in a clearly documented action). Keep unknown-action error message updated.
2. **Alternative**: reuse reliability subscription channel only for internal diagnostics, not user alert events.

Given current shared-key/no-per-client-permission model, all authenticated WS clients can subscribe to alert events but payloads must not expose secrets. Document that per-client isolation is limited until Phase 22. Event delivery is best-effort over WS; persistent history is available via REST.

Protect against slow consumers with existing bounded queue drop-oldest behavior. Do not create unbounded alert queues.

## 10. Client access control

- Current state: all valid API keys are equivalent; no per-client ACLs.
- Phase 23 will enforce API-key authentication on all new endpoints.
- Alert records will store `client_id` as a non-secret creator identifier derived from `client_identifier(request, settings)` when creating through REST, if useful for audit; however, read/update/delete isolation cannot be strongly enforced without Phase 22. Document this clearly.
- No endpoint will expose or modify global Telegram token/chat config.
- `POST /api/v1/notifications/test` will be protected by API key and should be treated as admin-capable in deployment; docs must warn that any holder of the shared API key can trigger it until Phase 22.

## 11. Alert lifecycle and duplicate prevention

- Persist `runtime_state` for crossing side, last candle epoch, last condition active flag, last baseline, and last trigger fingerprint.
- Dedupe key examples: `alert:{id}:cross:{target}:above:{epoch_or_transition_id}`, `alert:{id}:candle_close:{symbol}:{tf}:{epoch}`, `feed:{symbol}:{condition}:{state}:{bucket}`.
- One-time alerts: after trigger, set `enabled=false` or `status=TRIGGERED` and do not retrigger unless explicitly re-enabled/reset.
- Repeating alerts: respect `cooldown_seconds`; keep `ACTIVE` or move through `TRIGGERED` briefly with clear transition.
- Expiration: evaluator checks `expires_at` before evaluation; mark `EXPIRED` and persist event.
- Restart recovery: load alerts from DB, seed runtime state from stored state and current snapshot/candle cache without emitting false historical triggers. For crossing alerts, initialize last side from latest valid quote/candle close but only fire on future transitions.

## 12. Monitoring and diagnostics

`GET /api/v1/alerts/health` returns:

- `engine.running`, `evaluation_enabled`, `last_evaluation_at`
- counts: active, paused, triggered, expired, error
- event counts: detected total/window, persisted
- notification counts: pending, retrying, delivered, failed
- queue sizes/capacities
- Telegram: enabled, configured (bool only), last_success_at, last_failure_at, last_error_sanitized
- startup/restart info

Do not expose tokens, chat IDs in cleartext unless explicitly safe/masked, or raw request URLs.

## 13. Startup/shutdown and Windows behavior

- Construct alert engine/dispatcher in `create_app` lifespan.
- Start only when `DISABLE_BACKGROUND` is false; tests may start/drive components explicitly.
- Use `asyncio.create_task(..., name="alert-engine")` / `notification-dispatcher`; cancel and await on shutdown.
- Ensure no duplicate workers on reload by tying to app lifespan only.
- On shutdown, stop accepting new work, flush/persist in-flight delivery status best-effort, close httpx client.
- Keep local-only defaults: `127.0.0.1:8080`, `mt5.nazbeen.test`, no public exposure.

## 14. Testing strategy

Automated tests (pytest, FakeMT5, TestClient, temp SQLite, `DISABLE_BACKGROUND=True`):

- Alert schema/config validation, symbol validation, suffix symbols.
- Price above/below/crossing/approaching, duplicate crossing prevention.
- Candle close/forming exclusion/body/range/large movement.
- Spread threshold/return/expansion with symbol metadata.
- EMA/ATR optional alerts on closed candles.
- Cooldown, expiration, one-time/repeating behavior.
- Restart recovery and dedupe persistence.
- Event persistence when Telegram unavailable.
- Telegram formatting, escaping, timeout/failure/retry limit, no token logging.
- Dispatcher bounded queue and dedupe.
- WS alert event delivery, auth, slow consumer behavior, no unauthorized pre-auth access.
- CORS methods for POST/PATCH/DELETE.
- Existing suites remain green.

Live tests not claimed unless actually run: MT5 live and real Telegram delivery.

## 15. Documentation deliverables

- `docs/PHASE_23_IMPLEMENTATION_PLAN.md` (this file)
- `docs/PHASE_23_MARKET_ALERTS_TELEGRAM.md`
- `docs/PHASE_23_COMPLETION_REPORT.md`
- `README.md` concise Phase 23 section
- `.env.example` updates
- example scripts: create price alert, list alerts, test Telegram delivery (no real secrets)

## 16. Security risks and mitigations

| Risk | Mitigation |
|---|---|
| Telegram token leak in logs/errors/docs | Never log token/URL; sanitize exceptions; redact config; test for absence. |
| User-provided alert name/message injection into Telegram formatting | Escape/normalize all untrusted fields; no Markdown from raw user input. |
| Alert storms / notification floods | Dedupe keys, cooldowns, per-condition active suppression, bounded queues, rate limits, retry caps. |
| Duplicate workers on startup/reload | Lifespan-owned tasks only; guard start/stop; tests assert idempotent start. |
| Blocking event loop | `asyncio.to_thread` for DB/MT5; async dispatcher; httpx timeout. |
| Unauthorized global config changes | No public endpoint for Telegram secrets; env-only configuration. |
| Shared API key limits per-client isolation | Store creator identifier non-secretly; document Phase 22 limitation; filter carefully if implemented. |
| False positives on restart | Persist runtime state; seed from current snapshot; do not emit historical crossing/candle events. |
| Invalid symbol / wrong instrument | Validate through SymbolService/broker metadata; reject unknown symbols. |
| Public exposure | Keep bind/Caddy/local-domain defaults local-only; do not add public config. |

## 17. Implementation sequence

1. **Audit complete** — this plan.
2. **Config/schema foundation** — add Settings/env vars/validators/public summary safe fields; add Pydantic alert schemas.
3. **DB models/migration/repository** — alerts, alert_events, notification_deliveries, schema marker, repository CRUD/query helpers.
4. **Condition evaluators** — pure functions for price/spread/candle/feed/technical conditions with deterministic tests.
5. **Alert engine** — load/register/evaluate alerts, runtime state, dedupe/cooldown/expiry/restart recovery, collector hooks.
6. **Telegram + dispatcher** — Telegram client, delivery queue, retries, delivery persistence, test notification.
7. **REST API** — alerts/alert events/notifications endpoints, request validation, CORS method update.
8. **WebSocket integration** — alert/notification event types and subscription flow; preserve existing contracts.
9. **Docs/examples** — README, phase docs, completion report, example scripts.
10. **Verification** — run full pytest, targeted new suites, lint/compile checks, secret/log review, git diff sanity.

## 18. Testing and verification commands

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m pytest -q tests/test_phase23_*.py
python -m compileall -q app scripts tests examples
git diff --check
```

Live Telegram/MT5 tests only if credentials and environment are available; otherwise report as not run.

## 19. Completion criteria

Phase 23 is complete only when:

- Alert engine evaluates supported alert types from the existing shared collector.
- Alert CRUD/lifecycle/event/health APIs work and are authenticated.
- Telegram delivery works through mocked tests, with safe failure handling and no secret exposure.
- WebSocket emits additive alert/notification events without breaking existing event contracts.
- Duplicate notifications/restart storms are prevented by persisted state/dedupe.
- Existing and new automated tests pass.
- Documentation and completion report accurately reflect implemented behavior and limitations.
