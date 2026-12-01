# Phase 20 Implementation Plan — Data Quality & Feed Reliability Engine

## 1. Scope and constraints

Phase 20 is an additive reliability upgrade to the existing Nazbeen MT5 Market Data API. It will:

- keep the existing FastAPI/SQLite/serialized-MT5 architecture;
- preserve all Phase 17, 18, and 19 endpoints and response semantics;
- create no new MT5 connector, no second collector, and no new database;
- remain read-only and deterministic, with no AI/LLM-based validation;
- avoid trading functionality and Phase 21 gap repair;
- remain lightweight on Windows/i3/8GB by reusing observations already made by the shared collector and bounded requested data.

Current verified baseline before Phase 20:

```text
.venv\Scripts\python.exe -m pytest -q
189 passed, 1 warning
```

The warning is the pre-existing Starlette/httpx `TestClient` deprecation notice.

---

## 2. Audit findings

### 2.1 Architecture and API

- `app/main.py` builds all services in one lifespan and registers them through `AppContext` (`app/dependencies.py`). New services should be added there.
- Standard envelope is `ok()` from `app/api/__init__.py`; errors already use the shared handlers and request IDs.
- REST auth is header-only via `require_api_key`; query-string keys are WebSocket-only compatibility behavior.
- `HistoryLimiter` protects history endpoints; Phase 20 symbol quality checks that request candles must acquire one slot for the whole request.
- Existing endpoints:
  - public: `/`, `/docs`, `/health`, `/status`, `/openapi.json`;
  - authenticated: `/ready`, `/events`, `/connection`, `/symbols`, `/quotes`, `/quote/{symbol}`, `/market/*`, `/candles/{symbol}`, `/ticks/{symbol}`, `/account`.
- `/health`, `/ready`, `/status`, and `/events` can be extended additively without changing existing field meanings. Strict response models exist for candles, context, and snapshot; new Phase 20 endpoints will use their own models.
- WebSocket `/ws/market` already has auth, origin checks, frame caps, client caps, bounded queues, heartbeats, and subscribe/unsubscribe actions. Reliability messages should be opt-in and use the existing connection manager.

### 2.2 MT5, collector, clock, and caches

- `MT5ConnectionManager.call()` is the only safe serialized MT5 access boundary. It holds an `RLock` and must remain the sole MT5 access path.
- `ConnectionMonitor` tracks terminal connection transitions and invokes existing bounded reconnect logic. It does not evaluate feed freshness.
- `MarketCollector` is the single observation point for quotes and candle streams. It already tracks poll count, latency, last error, and candle epochs, but:
  - stale quotes still have `status == "ok"` and call `manager.mark_success()`;
  - there is no per-symbol state, no last-change tracking, no consecutive stale/error counters, and no feed event emission;
  - candle polling fetches only two candles for stream dedupe and cannot detect intermediate gaps;
  - candle poll failures are debug-only.
- `QuoteService.quote_from_tick()` provides bid/ask/spread, broker-to-UTC timestamp, age, stale window, `is_fresh`, and availability. It clamps negative age to zero, so future skew is not currently flagged.
- `QuoteCache` recomputes freshness at read time and stores a monotonic `_updated` receipt time. It keeps only the latest quote and has no history.
- `BrokerClock` centralizes broker-time/UTC conversion, completion, tick milliseconds, and MN1 calendar rollover. `describe()` exposes source/warnings. It has no drift metric and should be read, not mutated, by reliability reporting.
- `DataValidator` already validates OHLC, deduplicates candles/ticks, sorts, and validates tick identity.
- Phase 18 `analytics.py` provides weighted quality scoring, spread elevated/abnormal classification, duplicate/monotonicity checks, and UNKNOWN suppression.
- Phase 19 `snapshot/` provides partial failure semantics, duplicate/order warnings, candle freshness labels, and retrieval synchronization. These are request-local and must not be duplicated.

### 2.3 Tests, docs, config, and examples

- Baseline suite has 189 collected cases. Tests use mocked `FakeMT5`; no live broker verification is claimed.
- `FakeMT5` has stale/failure controls but lacks deterministic clock injection and rich feed sequences. Additive controls are needed.
- `DISABLE_BACKGROUND=true` means background loops do not start in tests; tests must call collector poll methods directly or exercise pure tracker APIs.
- `.env.example` currently omits `DISABLE_BACKGROUND`; Phase 20 will add it.
- Existing docs pattern is a pair: implementation plan plus methodology doc. Phase 20 needs `docs/PHASE_20_DATA_QUALITY_RELIABILITY.md`.
- `examples/nextjs_client.ts` already uses server-only `API_KEY`/`MT5_API_KEY`; no `NEXT_PUBLIC_*` API-key variable remains. Preserve this.

### 2.4 Existing reliability functionality to reuse

- API auth, request IDs, envelope, and error handling.
- `MT5ConnectionManager` state and reconnect logic.
- `ConnectionMonitor` transition events.
- Shared collector observations and WebSocket fan-out.
- Quote freshness and no-fabrication behavior.
- Broker clock conversion and candle completion.
- OHLC validation, dedupe, and ordering utilities.
- Phase 18 spread and quality calculations.
- Phase 19 partial failure and synchronization semantics.
- Existing `ServiceEvent` storage through `record_event()` and `recent_events()`.

### 2.5 Missing functionality

- No continuous feed state model or per-symbol/per-timeframe reliability history.
- No frozen-feed detection based on observation advancement and value changes.
- No candle gap detection, expected/missing interval count, or gap severity.
- No persistent anomaly/spread history or price-jump detector.
- No global feed-health classification distinct from terminal connectivity.
- No reliability event dedupe/cooldown/recovery model or event retention pruning.
- No opt-in WebSocket reliability events.
- No documented deterministic score calculation for feed reliability.

---

## 3. Proposed architecture

Create a new additive package:

```text
app/reliability/
├── __init__.py
├── models.py        # internal dataclasses/enums for observations and issues
├── freshness.py     # quote freshness, validity, anomaly, and spread analysis
├── candles.py       # candle integrity, continuity/gap, and completeness checks
├── scoring.py       # weighted quality score and severity overrides
├── tracker.py       # bounded in-memory observation state and issue lifecycle
└── engine.py        # orchestration over existing services, no new MT5 access
```

Add:

- `app/schemas/reliability.py` for Pydantic response contracts.
- `app/api/reliability.py` for the new authenticated REST endpoints.
- wiring in `app/dependencies.py`, `app/main.py`, and `app/api/router.py`.

Observation flow:

1. `MarketCollector._poll_quotes()` records each normalized quote in `ReliabilityTracker` after cache update.
2. `MarketCollector._poll_candles()` records completed candle epochs and basic integrity flags after its existing dedupe.
3. `ConnectionMonitor` records terminal connection transitions through the tracker in addition to its existing collector event.
4. REST quality requests use `MarketContextEngine.public` accessors and one `HistoryLimiter` slot; they do not create another poll loop.
5. The engine derives feed health, per-symbol quality, events, and recoveries from tracker state plus existing service stats.
6. Diagnostic events are persisted through existing `record_event()`; WebSocket reliability messages are opt-in and published through existing subscription infrastructure.

No reliability code calls MetaTrader5 directly. No new background loop is started.

---

## 4. Reliability check definitions

### 4.1 Feed lifecycle

Use only states that fit the current architecture:

- `INITIALIZING`
- `CONNECTING`
- `CONNECTED`
- `HEALTHY`
- `DEGRADED`
- `RECONNECTING`
- `DISCONNECTED`
- `ERROR`

Track separately:

1. terminal process running (`terminal_info.connected`);
2. MT5 API initialized (`manager.inspect()`);
3. broker connected (same terminal connection signal);
4. market data available (quote with valid bid/ask);
5. quotes actually updating (advancing observation timestamp or changed values).

A connected terminal with stale or frozen observations is `DEGRADED`, never `HEALTHY`.

### 4.2 Quote freshness

Per symbol:

- `FRESH`: within the symbol-aware stale window.
- `STALE`: beyond stale but within expired window.
- `EXPIRED`: beyond expired window.
- `MISSING`: no quote or unavailable status.
- `UNKNOWN`: unusable/invalid inputs.

Measure and report separately:

- broker quote timestamp age (`timestamp`);
- collector observation age (`received_at`/cache `_updated`);
- time since bid/ask values last changed.

Symbol-aware profiles are configured with `DQ_FRESHNESS_PROFILES`, e.g. `DEFAULT=30:90,XAU*=90:300,EUR*=20:60`. Quiet/weekend multipliers widen thresholds to avoid false alarms. Session awareness is approximate and documented as unverified.

### 4.3 Frozen feed

Detect when:

- no new quote observation advances within the detection window while market activity is expected;
- all monitored symbols are simultaneously stale/expired;
- cached quotes remain while MT5 reports disconnected;
- collector observations stop;
- quote timestamps stop advancing while observations continue.

Do not classify solely because bid/ask is unchanged. Require observation timestamps to stall or the configured active-window rules to be satisfied. Include status, reason, detection time, duration, affected symbols, and recovery state.

### 4.4 Candle integrity and continuity

Validate:

- finite positive OHLC values;
- `high >= max(open, close, low)` and `low <= min(open, close, high)`;
- valid UTC epochs and stable conversion metadata;
- chronological order and duplicate epochs;
- future-dated candles beyond configured tolerance;
- boundary alignment where the timeframe has deterministic boundaries;
- `COMPLETED`/`FORMING`/`UNKNOWN` from existing `BrokerClock` completion.

Gap detection compares consecutive epochs to expected intervals. Weekend and configured quiet windows produce `likely_expected=True` with `INFO`; unexplained gaps produce severity based on missing interval count. Holidays cannot be verified and are reported as `likely_expected=False` with a limitation note. No repair is performed.

### 4.5 Quote and price anomalies

Validate bid/ask positivity, bid <= ask, nonnegative spread, finite values, timestamp plausibility, and future skew. Price jumps use the configured absolute percentage floor and ATR multiplier from recent completed candles. Spread uses Phase 18 thresholds and a bounded rolling window for average/median/max/deviation. Abnormal values are flagged with measured value, threshold, severity, and explanation; they are never discarded by the API.

### 4.6 Quality score

Score 0–100:

```text
weighted_score = sum(weight_i * passed_i) / sum(weights) * 100
coverage      = usable_checks / required_checks
final_score   = weighted_score * coverage
```

Critical failures (no MT5, missing quote, invalid OHLC, frozen feed, future timestamp beyond tolerance, crossed market) force grade `UNUSABLE` regardless of numeric score.

Grades: `EXCELLENT`, `GOOD`, `FAIR`, `POOR`, `UNUSABLE`.

Every report includes checks performed, passed/failed checks, warnings, missing data, affected symbols/timeframes, score explanation, and non-predictive disclaimer. The score is reliability only, never trade/signal confidence.

### 4.7 Global feed health

- `HEALTHY`: MT5 initialized/connected, collector active, observations advancing, no critical issue.
- `DEGRADED`: connected but stale/frozen/gapped/anomalous or partial retrieval failures.
- `DOWN`: disconnected or no usable feed across monitored symbols.
- `UNKNOWN`: insufficient observations.

One inactive symbol does not mark the system `DOWN`; global health uses a configurable ratio of healthy monitored symbols and critical connection/collector state.

### 4.8 Events and recovery

Reuse `ServiceEvent` with `kind="reliability"` and structured details:

- `event_type`, `severity`, `symbol`, `timeframe`, `status`, `reason`, `measured`, `threshold`, `details`, `recovery`.

Deduplicate by `(event_type, symbol, timeframe)` with a cooldown. Open issues store `first_seen`, `last_seen`, and recovery time/duration. Recovery emits a matching recovery event. Persist only transitions, not every poll. Add retention pruning bounded by `DQ_EVENT_RETENTION_HOURS`.

---

## 5. Threshold configuration

Add validated settings to `app/config.py` and `.env.example`, including:

| Setting | Purpose |
|---|---|
| `DQ_FRESHNESS_PROFILES` | Symbol-aware stale:expired seconds overrides |
| `DQ_QUIET_FRESHNESS_MULTIPLIER` | Widen thresholds outside active windows |
| `DQ_WEEKEND_FRESHNESS_MULTIPLIER` | Widen thresholds on weekends |
| `DQ_ACTIVE_UTC_WINDOWS` | Approximate active windows, e.g. `7-16,12-21` |
| `DQ_FUTURE_TOLERANCE_SECONDS` | Allowed future timestamp skew |
| `DQ_FROZEN_WINDOW_SECONDS` | Frozen detection window |
| `DQ_FROZEN_MIN_OBSERVATIONS` | Minimum observations before freeze detection |
| `DQ_FROZEN_ALL_SYMBOLS_RATIO` | Ratio for global all-symbols freeze |
| `DQ_CANDLE_GAP_TOLERANCE_SECONDS` | Ignore single small gaps up to this duration |
| `DQ_GAP_LOW_MULTIPLIER`, `DQ_GAP_MEDIUM_MULTIPLIER`, `DQ_GAP_HIGH_MULTIPLIER` | Missing-interval severity |
| `DQ_PRICE_JUMP_MIN_PCT`, `DQ_PRICE_JUMP_ATR_MULTIPLIER` | Price anomaly thresholds |
| `DQ_SPREAD_WINDOW` | Bounded spread observations |
| `DQ_MAX_OBSERVATIONS_PER_SYMBOL` | Bounded tracker memory |
| `DQ_MAX_TRACKED_SYMBOLS` | Bounded tracker keys |
| `DQ_EVENT_COOLDOWN_SECONDS` | Event dedupe window |
| `DQ_EVENT_RETENTION_HOURS` | Reliability event retention |
| `DQ_MAX_EVENT_QUERY_LIMIT` | Maximum event query size |
| `DQ_QUALITY_WEIGHTS` | Configurable quality weights |

Reuse existing `CONTEXT_SPREAD_*`, `CONTEXT_QUALITY_*`, `CONTEXT_MIN_CANDLES`, `MARKET_POLL_INTERVAL`, and `QUOTE_STALE_MULTIPLIER` settings where possible. Validate ranges, ordering, profile syntax, and weight normalization in `Settings._validate()`.

---

## 6. API endpoints

All new endpoints are authenticated, use request IDs and the standard envelope, and are rate-limit aware where history is accessed.

### A. `GET /api/v1/market/feed-health`

Returns global status, MT5/collector status, feed activity, last update, uptime, reconnect metrics, active warnings, per-symbol summary, and global quality score/grade.

### B. `GET /api/v1/market/quality/{symbol}`

Parameters:

- `timeframe` (default from settings)
- `lookback` (bounded)
- `include_candle_checks`
- `include_quote_checks`
- `include_spread_checks`

Returns quote quality, candle quality, spread quality, freshness, gaps, anomalies, score, grade, usable flag, warnings, and non-predictive disclaimer.

### C. `GET /api/v1/market/reliability/events`

Parameters:

- `limit`
- `symbol`
- `severity`
- `event_type`
- `status`
- `start`, `end` (ISO UTC)

Filters existing `ServiceEvent` rows by structured `details`; no new table.

### D. Diagnostics extension

Add additive reliability summary to authenticated `/api/v1/ready`. Leave public `/health` and `/status` field meanings unchanged.

### E. WebSocket

Add opt-in actions:

```json
{"action": "subscribe_reliability"}
{"action": "unsubscribe_reliability"}
```

Authenticated clients receive low-frequency `reliability_event` frames with sanitized event details. Existing queue backpressure remains in effect.

---

## 7. Storage requirements

- Use existing SQLite `ServiceEvent` rows; no schema change.
- Add retention pruning for reliability events using `created_at`.
- Keep all longitudinal detail in the bounded in-memory tracker; do not store every poll.
- No credentials, API keys, account login, broker path, or password appears in events.

---

## 8. Tests

Add:

- `tests/test_phase20_freshness.py` — fresh/stale/expired/missing/unknown, future timestamps, one-sided/invalid quotes, price jumps, spread classification.
- `tests/test_phase20_candles.py` — valid/invalid OHLC, NaN/inf, duplicates, ordering, future candles, completion, gaps, expected weekend/quiet gaps.
- `tests/test_phase20_scoring.py` — grades, critical override, missing data, partial coverage, explanation/disclaimer.
- `tests/test_phase20_tracker.py` — bounded windows, frozen detection, cooldown/dedupe, recovery duration, event payloads.
- `tests/test_phase20_api.py` — auth, envelope/request IDs, schemas, rate limits, invalid symbol/timeframe, partial failures, docs/env/examples alignment.
- `tests/test_phase20_websocket.py` — authenticated opt-in, event delivery, unsubscribe, no flooding, slow consumer handling.

Modify `tests/conftest.py` with deterministic reliability controls while preserving all existing fixtures.

Required commands after implementation:

```powershell
.venv\Scripts\python.exe -m pytest -q
python -m compileall -q app scripts tests examples
git diff --check
node --experimental-strip-types --input-type=module -e "await import('./examples/nextjs_client.ts'); console.log('ok')"
```

Report actual results. No live MT5 validation will be claimed.

---

## 9. Performance considerations

- No new polling loop, thread per symbol, or process.
- Tracker uses bounded `deque`s and thread-safe locks; memory is capped by settings.
- Quote/candle observation happens inside the existing collector calls.
- Candle checks on REST requests use bounded lookback and one `HistoryLimiter` slot.
- No full historical scans; gap checks operate on the returned bounded series.
- Event writes are transition-only and deduplicated with cooldowns.
- WebSocket reliability messages are opt-in and low-frequency.
- Blocking MT5/SQLite calls remain off the event loop.
- No new runtime dependency.

---

## 10. Risks and mitigations

| Risk | Mitigation |
|---|---|
| False frozen alarms during closed markets | Quiet/weekend multipliers, active UTC windows, observation-based detection, price-change separation |
| Duplicate events | Per-key cooldown and issue state machine |
| Event table growth | Retention pruning and transition-only writes |
| MT5 lock contention | Observe existing collector results; no additional polling |
| Response contract regressions | Additive fields only; strict new schemas; preserve public health semantics |
| Clock drift false positives | Reuse `BrokerClock.describe()` warnings; configurable future tolerance; never mutate clock |
| Holiday gaps flagged incorrectly | Document as limitation; `likely_expected=false` with reason rather than auto-repair |
| Slow WebSocket consumers | Reuse bounded queues and opt-in low-frequency messages |
| Secret leakage | No credentials in event details; reuse sanitized fields and server-only client keys |

---

## 11. Explicit non-goals

- No Phase 21 gap repair or cache recovery.
- No AI/LLM-based diagnosis.
- No order execution or trading suggestions.
- No new MT5 connector or database.
- No replacement of existing health/context/snapshot endpoints.
