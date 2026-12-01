# Phase 24 — Market Event Intelligence & Advanced Detection Engine (Implementation Plan)

## 1. Current architecture (audited)

- **Entry/lifecycle**: `app/main.py` (`create_app`, lifespan). Startup creates SQLite via `create_database()` and wires a single `AppContext` in `request.app.state.context` (`app/dependencies.py`). Background loops are gated by `DISABLE_BACKGROUND`; `AlertEngine` is started even in background-off mode (loads persisted alerts). Shutdown stops collector/monitor/history/alerts and disposes DB engine.
- **FastAPI routing**: `app/api/router.py` prefixes `/api/v1` and includes `health`, `connection`, `symbols`, `quotes`, `market`, `snapshot`, `candles`, `history`, `ticks`, `account`, `reliability`, `alerts`, `notifications`. WebSocket mounted separately in `main.py` as `app/websocket.router` at `/ws/market` (`router = APIRouter(tags=["websocket"])` in `app/api/websocket.py`).
- **MT5 layer**: `app/mt5/*` (`connection.py`, `quotes.py`, `candles.py`, `ticks.py`, `account.py`, `symbols.py`, `timeframes.py`, `clock.py`). Read-only operations; symbol names broker-native.
- **Shared collector**: `app/services/market_collector.py` is the single poll loop. Produces quote updates into `QuoteCache`, publishes WS quote/candle frames via `SubscriptionManager`, feeds `ReliabilityTracker`/`ReliabilityEngine`, stores stream candles into `HistoricalDataService.store_stream_candle()`, and hooks `AlertEngine.on_quotes/on_candle/on_feed_event`. Candle polling is throttled by wall-clock bucket + epoch dedupe per `(symbol,timeframe)`.
- **WebSockets**: `SubscriptionManager` (`app/services/subscription_manager.py`) manages authenticated clients, per-client symbol/candle sets, opt-in `reliability` and `alerts`, bounded queues (drop-oldest). `app/api/websocket.py` supports actions including `subscribe_candles`, `subscribe_reliability`, `subscribe_alerts`; publishes `welcome/auth_*`, subscription acks, `quote`, `candle`, reliability frames (via `publish_reliability`), and alert/notification frames (via `publish_alert_event`). Existing event names/types remain; Phase 24 will add new types under a stable envelope.
- **Database**: SQLAlchemy + SQLite (`app/database/*`). `Base.metadata.create_all(engine)` followed by `ensure_history_schema()` (`2026-11-28-history-v1`) and `ensure_alerts_schema()` (`2026-12-01-alerts-v1`). Tables: `service_events`, `symbol_metadata`, `collector_stats`, `schema_migrations`, `historical_candles`, `history_gaps`, `history_repair_jobs`, `alerts`, `alert_events`, `notification_deliveries`. Repositories in `app/database/repositories.py` and `app/history/repository.py`.
- **History/cache**: `app/history/service.py` (`HistoricalDataService`) is cache-first, enforces caps/ranges, dedupes/reorders validation, supports repair jobs/workers, and persists verified candles via `upsert_candles`. Stream candles are persisted from collector.
- **Market context + snapshots**: `app/context/engine.py`, `app/context/analytics.py`, `app/snapshot/engine.py` (reuses context + caches). Context exposes trend/regime/momentum/volatility/price position/spread/candle structure/session/quality (deterministic). Snapshots aggregate per timeframe with role labels and alignment/sync helpers.
- **Reliability**: `app/reliability/*` (tracker/engine/freshness/scoring/candles) reads collector observations and persists transition events via `ServiceEvent(kind="reliability")` with structured details. Exposed via `app/api/reliability.py`.
- **Alerts/Telegram (Phase 23)**: `app/alerts/*` evaluates alerts from collector hooks, persists `alerts`/`alert_events`/`notification_deliveries`, dispatches via `NotificationDispatcher` (bounded queue) to Telegram/internal WS (`publish_alert_event`). REST in `app/api/alerts.py`, `app/api/notifications.py`.
- **Auth/security**: Shared API key via `X-API-Key` (`settings.API_KEY` + optional `API_KEY_PREVIOUS`), constant-time compare (`core/security.py`). WS auth via query/header/first-message. `require_api_key` dependency for protected REST. CORS restricted to configured origins/methods. No per-client roles/scopes beyond shared key and ephemeral WS `client_id` (no Phase 22 persistent client model).
- **Config**: `app/config.py` (pydantic-like validation in practice via BaseModel-style usage patterns in repo; see file), `.env.example` lists all settings. Phase 23 added alert/Telegram settings.
- **Tests/docs/examples**: pytest with `tests/conftest.py` using `FakeMT5` and temp SQLite (`DISABLE_BACKGROUND=True`). Docs under `docs/PHASE_*.md`, examples under `examples/`.

## 2. Existing reusable components (do not duplicate)

- **Single MT5 access + single collector loop**: use `MarketCollector`, `QuoteCache`, `CandleCache`, `HistoricalDataService`, `CandleService`/`QuoteService`.
- **Deterministic analytics**: `app/context/analytics.py` (ATR, trend/regime/momentum helpers, completed_candles, structure counts patterns). Reuse and extend carefully (no signal claims).
- **Snapshot + context**: `MarketContextEngine`, `SnapshotEngine` for multi-timeframe context/series retrieval where appropriate.
- **Persistence stack**: SQLAlchemy models/migrations/repositories pattern; add new tables + schema marker via `migrations.ensure_*_schema()` style.
- **Event publishing**: `SubscriptionManager.publish_reliability`, `publish_alert_event`, `publish_all` (with opt-in flags). WS envelope patterns already present.
- **Alert integration hook point**: `AlertEngine` is fed by collector (`on_quotes/on_candle/on_feed_event`). Phase 24 can emit “market intelligence events” that either (a) feed a new alert rule type category later or (b) be exposed via REST/WS and optionally bridged into `alert_events`/alerts as a follow-up; Phase 23 alert system already exists — integration must be additive and opt-in.
- **Logging/security**: `core/logging.py`, `core/security.py`, request IDs middleware in `main.py`.

## 3. Missing capabilities (Phase 24 scope)

- No `app/intelligence/*` (or equivalent) package: no event models, detectors (structure/liquidity/FVG/displacement/volatility regime/session/prev-day-week/MTF confluence), event validation/classification/quality, event persistence, intelligence REST/WS endpoints, intelligence diagnostics.
- No persisted tables for market intelligence events/zones/regimes/sessions/confluence (only `alerts/alert_events/notification_deliveries`, `historical_candles`, `history_gaps`, `history_repair_jobs`, `service_events`).
- No REST endpoints under `/api/v1/market/events`, `/api/v1/market/structure|liquidity|fvg|regime|sessions|confluence/*`, `/api/v1/intelligence/*` (current `market.py` is context; no intelligence namespace).
- No WS event types like `market.*` / `market.intelligence.health` beyond existing `quote/candle/connection/reliability.* / alert.* / notification.*`.
- No event-driven confluence rules engine with stored rule IDs and deterministic evaluation.
- No session intelligence with timezone/DST-aware session windows (current `context.sessions` is basic; Phase 24 requires configurable sessions, session events, prev day/week levels/events).
- No permissions/scopes model beyond shared API key (no `market:*:read` permissions). Phase 22 not present; must integrate with current auth without new framework.
- No bounded event retention/pruning job for intelligence tables (beyond existing patterns).

## 4. Proposed event definitions (canonical names + payload shape)

All events are **deterministic**, derived from real candles/quotes/series already ingested. Timestamps are UTC ISO-8601. Every event includes `data_quality`/`quality` metadata.

### 4.1 Event envelope (WS + stored event JSON)
```json
{
  "event_id": "uuid",
  "event_type": "market.structure.break",
  "symbol": "EURUSDm",
  "timeframe": "M5",
  "timestamp": "2026-12-08T12:00:00Z",
  "data": {},
  "quality": {
    "detection_confidence": "HIGH|MEDIUM|LOW|INSUFFICIENT",
    "market_data_quality": "HIGH|MEDIUM|LOW|INSUFFICIENT",
    "reasons": []
  },
  "source": "Nazbeen MT5 Market Data API",
  "rule_id": null
}
```

### 4.2 Supported event types (initial set)
- Structure: `market.structure.swing_high`, `market.structure.swing_low`, `market.structure.hh`, `market.structure.hl`, `market.structure.lh`, `market.structure.ll`, `market.structure.break` (BOS), `market.structure.shift` (MSS/CHoCH, rule-defined), `market.structure.state_changed`
- Liquidity: `market.liquidity.equal_highs_detected`, `market.liquidity.equal_lows_detected`, `market.liquidity.zone_created`, `market.liquidity.zone_updated`, `market.liquidity.level_breach_high`, `market.liquidity.level_breach_low`, `market.liquidity.sweep_high`, `market.liquidity.sweep_low`
- FVG: `market.fvg.detected`, `market.fvg.updated`, `market.fvg.mitigated`, `market.fvg.invalidated`, `market.fvg.expired`
- Displacement/volatility candles: `market.displacement.detected`, `market.volatility.candle_classified`
- Regime: `market.regime.changed`, `market.regime.detected`
- Session: `market.session.open`, `market.session.close`, `market.session.high_updated`, `market.session.low_updated`, `market.session.range_completed`, `market.session.range_break`, `market.session.range_sweep`
- Reference levels: `market.level.approached`, `market.level.touched`, `market.level.crossed`, `market.level.broken`, `market.level.reclaimed`, `market.level.rejected` (with `data.level_key` in {PREDAY_HIGH,...,PREVWEEK_CLOSE})
- MTF: `market.mtf.alignment_changed`
- Confluence: `market.confluence.detected`
- Diagnostics: `market.intelligence.health` (optional WS)

## 5. Event detection algorithms (deterministic, configurable)

### 5.1 Candle normalization
- Use completed candles from cache/history/collector stream only for confirmations; forming candles allowed for live state updates but must be flagged in quality (`is_forming=true`). Never backfill future candles.

### 5.2 Structure detector
- Swing highs/lows via configurable `left/right` confirmation (default 3/3). Confirm at candle index `t-right` when pivot condition holds over window.
- Structure classification compares consecutive confirmed swings: HH/HL/LH/LL.
- BOS: confirmed break of last relevant structural level by wick or close (config). Record broken level, direction, method, reference swing, break candle (time/epoch/price).
- MSS/CHoCH: configurable rule based on prior bias + confirmed opposite break (documented). Do not conflate BOS/MSS/CHoCH in API labels except documented mapping.
- State: `BULLISH_STRUCTURE|BEARISH_STRUCTURE|RANGE_STRUCTURE|TRANSITIONING|UNKNOWN` from last N swings + breaks (rules in code + docs).

### 5.3 Liquidity detector
- Equal highs/lows: cluster confirmed swing highs/lows within tolerance. Tolerance modes: `points`, `price`, `atr_mult` (ATR of chosen TF). Symbol digits/points used; no hardcoded forex pip assumptions beyond config notes.
- Liquidity zones: represent levels/zones from equal clusters + PDH/PDL/PWH/PWL/session H/L/swing refs. Each zone has id, bounds, type, source, touches/strength proxy, status (`ACTIVE|MITIGATED|BROKEN|EXPIRED`).
- Sweeps: require prior zone/level exists; detect intrusion beyond boundary in candle range and close rejection per config (`wick_rejection` vs `close_rejection`) → classify `*_SWEEP`; simple break without rejection → `*_LEVEL_BREACH`.

### 5.4 FVG detector (3-candle)
- Bullish: candle3.low > candle1.high → gap [candle1.high, candle3.low].
- Bearish: candle3.high < candle1.low → gap [candle1.low, candle3.high].
- Track mitigation (% into gap) and status (`ACTIVE|PARTIALLY_MITIGATED|FULLY_MITIGATED|INVALIDATED|EXPIRED`) with configurable rules (first touch, 50%, full, close-based). Dedupe by `(symbol,tf,creation_candle_epoch,direction,upper,lower)` or stable hash.

### 5.5 Displacement detector
- Classify per candle using ATR-relative thresholds (config): body>=k1*ATR, range>=k2*ATR, body/range>=k3, close position, min body/range. Output measurements in event data.

### 5.6 Volatility/regime engine
- Reuse `app/context/analytics.py` regime/momentum/volatility where feasible; add explicit regime transition events with `previous_regime`, thresholds, measurements, duration counters (in-memory + persisted snapshots as needed). Classifications include TRENDING_UP/DOWN, RANGING, HIGH/LOW_VOLATILITY, VOLATILITY_EXPANSION/CONTRACTION, TRANSITIONING, UNKNOWN.

### 5.7 Session intelligence
- Timezone-aware sessions via `zoneinfo` (Windows may need tzdata). Internal UTC. Configurable windows (e.g., Asia/London/NY/overlap) in settings (new). Detect open/close events on boundary crossings using current time + candle context; track session high/low/range with state persisted per session key (symbol, session, date in session TZ). Avoid weekend/market-closed false positives using market availability/clock context.

### 5.8 Previous day/week levels
- Compute from completed D1/W1 (or derived from Mx series) with explicit session boundary rules (configurable; default UTC day/week boundaries documented). Emit events on approach/touch/cross/break/reclaim/reject using configurable criteria.

### 5.9 MTF intelligence
- Use `SnapshotEngine`/`MarketContextEngine` outputs per TF to derive per-TF structure/regime summaries and cross-TF alignment states: `FULLY_ALIGNED|MOSTLY_ALIGNED|MIXED|CONFLICTING|INSUFFICIENT_DATA|UNKNOWN`. Emit `market.mtf.alignment_changed` on transitions (deduped).

### 5.10 Confluence engine
- Rule-based, deterministic rules with IDs (e.g., `CF_SWEEP_FVG_BOS`). Each record lists event IDs, types, timestamps, evidence/conflicts, quality, rule_id. No scores presented as probabilities; optional numeric `confluence_score` only if formula is documented and deterministic (prefer count + rule matches). No BUY/SELL/ENTRY/EXIT.

## 6. Data requirements

- Prefer completed candles from `HistoricalCandle` cache / `CandleService` history and recent series from context snapshots; use collector stream for live ticks of events (mark forming). 
- ATR/lookbacks configurable per detector; enforce safe defaults and `max_lookback` caps to protect 8GB RAM/i3.
- Symbol metadata (digits/point) via `SymbolService` for tolerance/price math.
- No future data; all confirmations require right-side candles present (or explicit “pending confirmation” not emitted as finalized event until confirmed).

## 7. Database design (additive)

New schema marker, e.g. `2026-12-08-intelligence-v1` (via `ensure_intelligence_schema()`).

Proposed tables (names illustrative; follow repo naming):
- `intelligence_events`: id (uuid), event_type, symbol, timeframe(nullable), timestamp_utc, data (JSON), quality (JSON), source, rule_id, dedupe_key (unique where applicable), created_at. Indexes on (symbol, timestamp_utc), (event_type, timestamp_utc), (symbol, event_type, timestamp_utc), timeframe.
- `market_structure_state`: symbol, timeframe, state_json (latest swings/levels/state), updated_at. Unique (symbol,timeframe).
- `market_liquidity_zones`: id, symbol, timeframe, zone_type, source, price_low/high, status, strength_json, created_at, updated_at, closed_at. Indexes (symbol,timeframe,status).
- `market_fvg_zones`: id, symbol, timeframe, direction, upper/lower/midpoint, creation_epoch/candle_time, status, mitigation_pct, invalidation_rule, quality_json, created_at, updated_at. Indexes (symbol,timeframe,status).
- `market_regime_state`: symbol, timeframe, regime, previous_regime, measurements_json, thresholds_json, started_at, updated_at. Unique (symbol,timeframe) or versioned rows (prefer versioned rows with `id` + indexes).
- `market_session_ranges`: id, symbol, session_name, session_date_key, tz, start_utc/end_utc, high/low/range_size, status, completeness_json, updated_at. Unique (symbol,session_name,session_date_key).
- `market_reference_levels`: id, symbol, level_key (PREDAY_HIGH etc.), period_start_utc/period_end_utc, value, source_json, updated_at. Unique (symbol,level_key,period_start_utc).
- `market_confluence_records`: id, symbol, timeframe(nullable), rule_id, event_ids_json, evidence_json, conflicts_json, quality_json, created_at. Indexes (symbol,created_at),(rule_id).

Retention: configurable days per table group (e.g., `INTELLIGENCE_EVENT_RETENTION_DAYS`) with bounded pruning job (manual/periodic hook in maintenance) to avoid unbounded growth on low-resource machines.

## 8. API design

### 8.1 REST (under `/api/v1`, auth required)
- `GET /market/events` (filters: symbol, timeframe, event_type, from, to, limit, cursor/offset strategy consistent with repo)
- `GET /market/events/{event_id}`
- `GET /market/events/latest/{symbol}` (optional query timeframe/event_type)
- `GET /market/structure/{symbol}` and `GET /market/structure/{symbol}/{timeframe}`
- `GET /market/liquidity/{symbol}` and `GET /market/liquidity/{symbol}/{timeframe}`
- `GET /market/fvg/{symbol}` and `GET /market/fvg/{symbol}/{timeframe}`
- `GET /market/regime/{symbol}` and `GET /market/regime/{symbol}/{timeframe}`
- `GET /market/sessions/{symbol}` and `GET /market/sessions/{symbol}/history`
- `GET /market/confluence/{symbol}` (filters: timeframe, rule_id, from, to, limit)
- `GET /intelligence/health`
- `GET /intelligence/config`
- `GET /intelligence/stats`

All responses use existing `ok()` envelope where applicable. Validate inputs; enforce caps.

### 8.2 WebSocket
- Extend `SubscriptionManager` with opt-in `intelligence` (or reuse `alerts` channel carefully) to avoid breaking clients: add `subscribe_intelligence`/`unsubscribe_intelligence` actions and publish types: `market.structure.*`, `market.liquidity.*`, `market.fvg.*`, `market.displacement.*`, `market.regime.*`, `market.session.*`, `market.level.*`, `market.mtf.alignment_changed`, `market.confluence.*`, `market.intelligence.health`. Document delivery as best-effort (bounded queue drops oldest like current behavior).

## 9. Performance considerations (8GB RAM, i3, Windows)

- No per-symbol/per-detector threads beyond existing loops; run evaluation synchronously in collector maintenance ticks or a small scheduled task in the same event loop context (async) with bounded work per tick.
- Incremental processing: track last processed candle epoch per `(symbol,timeframe)` for each detector; only scan new completed candles.
- Cap lookbacks via settings (e.g., `INTELLIGENCE_MAX_LOOKBACK_CANDLES`, `INTELLIGENCE_MAX_ZONES_PER_SYMBOL_TF`). Use indexed SQLite queries.
- Cache symbol info and recent computed state in memory (bounded dicts with LRU/size caps).
- Avoid recomputing full history per poll; reuse `HistoricalDataService` cached reads and `CandleCache`.
- Rate-limit event emission (dedupe keys + cooldowns) to prevent DB/WS storms.

## 10. Security considerations

- Remain local-first (bind 127.0.0.1), no public exposure guidance changes.
- All new REST endpoints require `require_api_key` (same as current protected routes). WS intelligence events require authenticated + opted-in client.
- No secrets in logs/events. Validate all query/body params (symbol whitelist via existing symbol service validation patterns, timeframe normalization, enums).
- If client permissions (Phase 22) appear later, add permission checks; for now document that shared key grants access (consistent with Phase 23 note). Do not invent a second auth system.

## 11. Implementation sequence (concrete)

1. **Plan file** (this document) — done in this step.
2. **Config + settings**: add Phase 24 settings (detector enable flags, lookbacks, tolerances, session windows TZ strings, retention days, queue caps) to `app/config.py` and `.env.example`.
3. **DB schema**: add models in `app/database/models.py`, `migrations.ensure_intelligence_schema()` with marker `2026-12-08-intelligence-v1`, wire in `create_database()`/`session.py`.
4. **Core package**: create `app/intelligence/` with submodules: `__init__`, `common.py` (quality, envelope builders, dedupe helpers), `state.py` (in-memory bounded state stores), `repository.py` (persistence helpers), `engine.py` (orchestrator), detectors: `structure.py`, `liquidity.py`, `fvg.py`, `displacement.py`, `regime.py`, `sessions.py`, `reference_levels.py`, `mtf.py`, `confluence.py`.
5. **Engine integration**: add `IntelligenceEngine` to `AppContext`, hook into `MarketCollector` (after candles stored / on candle events, and optionally on quotes for live sweeps marked carefully) and into maintenance ticks. Ensure no second MT5 poll loop.
6. **Persistence + pruning hooks**: implement repository writes with transactions, dedupe keys, bounded retention cleanup callable (invoked periodically or on-demand endpoint stats action not required; at minimum provide function and call sparingly).
7. **REST**: add `app/api/intelligence.py` and `app/api/market_intelligence.py` (or extend `market.py`) per routes; register in `router.py`.
8. **WebSocket**: extend `SubscriptionManager` + `websocket.py` for intelligence subscriptions and publish events from engine.
9. **Alerts bridge (optional, additive)**: if low-risk, allow mapping selected intelligence events to `AlertEngine.on_feed_event`-style signals or document as future; do **not** break existing alerts. Prefer exposing events via REST/WS first; alert rule types can be extended later (note in report).
10. **Tests**: `tests/test_phase24_*.py` with synthetic candles/mocks (no live MT5). Cover detectors, persistence basics, REST smoke, WS subscription smoke where feasible.
11. **Docs**: `docs/PHASE_24_MARKET_EVENT_INTELLIGENCE.md`, update `README.md`, `docs/PHASE_24_COMPLETION_REPORT.md`.
12. **Verify**: `python -m compileall -q app scripts tests examples`, targeted pytest, full pytest, `git diff --check`. Report results honestly.

## 12. Test plan (summary)

- **Unit (deterministic)**: swing detection, HH/HL/LH/LL, BOS/MSS rules (documented), equal levels tolerance, sweep vs breach classification, 3-candle FVG creation/mitigation/invalidation, displacement thresholds, regime transitions, session boundaries (including TZ), prev day/week level events, MTF alignment states, confluence rule matching.
- **Persistence**: schema migration creates tables, insert/query events/zones with indexes behavior sanity, dedupe prevents duplicates.
- **API**: auth required, validation errors, pagination/limits, response envelope shape.
- **WS**: subscribe/unsubscribe intelligence, receive published event envelope (mocked publish path).
- **No live MT5** in default test suite; use `FakeMT5` + synthetic series helpers.

## Backward compatibility guarantees

- No changes to existing endpoint paths/response shapes for current APIs.
- Existing WS actions/types unchanged; new actions/types are additive.
- Existing DB tables unchanged except additive tables and new schema marker row.
- Collector/Alert/History/Reliability behavior unchanged except optional additional hooks that are no-ops when intelligence disabled.

## Risks / honest notes

- ICT/SMC terminology is interpreted via configurable, documented rules (not universal truth).
- Liquidity “pools” are inferred from price structure, not broker order books.
- Session/DST handling depends on system tzdata on Windows; tests use fixed TZ inputs where possible.
- Full Phase 24 is large; implementation will be delivered incrementally with compile/tests at milestones and a final full verification report.