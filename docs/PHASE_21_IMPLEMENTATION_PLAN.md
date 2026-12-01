# Phase 21 Implementation Plan — Historical Cache, Candle Gap Repair & Data Recovery

## 1. Scope and constraints

Phase 21 is an additive historical-data upgrade to the existing Nazbeen MT5 Market Data API. It will:

- keep the existing FastAPI, SQLite, serialized-MT5, read-only architecture;
- preserve all Phase 17, 18, 19, and 20 endpoints and response semantics;
- create no new MT5 connector, no second collector, no new database, and no trading functionality;
- reuse `MT5ConnectionManager.call()` for every MT5 history read;
- reuse `CandleService.get_candles()`, `BrokerClock`, `DataValidator`, `HistoryLimiter`, `ServiceEvent`, and existing auth/request-ID/envelope handling;
- remain lightweight on Windows/i3/8GB with bounded storage, bounded queries, bounded queues, and short transactions;
- never fabricate or interpolate candles; report unavailable data honestly;
- not start Phase 22.

Verified baseline before Phase 21:

```text
.venv\Scripts\python.exe -m pytest -q
234 passed, 1 warning
```

The warning is the pre-existing Starlette/httpx `TestClient` deprecation notice. Phase 20 changes are still uncommitted on `main` at HEAD `3d4d7f6`; Phase 21 will also remain additive and uncommitted unless the user asks otherwise.

---

## 2. Full repository audit findings

### 2.1 Database, ORM, and migrations

- Database is SQLite only: `DATABASE_URL=sqlite:///./data/market_data.db`, resolved by `Settings.database_path`.
- `app/database/session.py::create_database()` creates the directory, an engine (`check_same_thread=False`, `pool_pre_ping=True`), runs `Base.metadata.create_all(engine)`, and returns `engine` plus one `sessionmaker`.
- Live database contains only three user tables:
  - `service_events` (diagnostics; also reused by Phase 20 reliability);
  - `symbol_metadata` (currently unused by application code);
  - `collector_stats` (2-day rolling diagnostics).
- No candle, tick, history, gap, repair, or cache table exists. No migration framework, migration folder, or SQL migration files exist.
- Repository functions in `app/database/repositories.py` are short-lived, fail-soft helpers for events and collector stats only.
- Existing data must be preserved. Schema extension will use additive `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` behavior through SQLAlchemy plus a version marker table.

### 2.2 Existing historical retrieval and caches

- `CandleService.get_candles(symbol, timeframe, limit=None, start=None, end=None, info=None)` is the only history accessor:
  - normalizes timeframe via `normalize_timeframe()`;
  - caps `limit` to `MAX_CANDLE_LIMIT` (default 5000);
  - caps UTC range to `MAX_CANDLE_RANGE_DAYS` (default 365);
  - validates symbol via `symbol_info` unless `info` is supplied;
  - uses `copy_rates_range()` for bounded ranges and `copy_rates_from_pos()` for recent mode;
  - normalizes through `DataValidator.normalize_candles()` and `BrokerClock.convert_candles()`;
  - returns `{"symbol","timeframe","count","limit","candles","source":"mt5_history"}`.
- `MT5ConnectionManager.call()` holds an `RLock`; all MT5 access must continue through it. Individual calls are serialized, but a multi-call retrieval sequence is not atomic.
- `BrokerClock` is the sole broker-time/UTC conversion boundary. Stored candles will use UTC epochs already converted by `CandleService`.
- Completion uses `BrokerClock._is_completed()`: UTC epoch + timeframe seconds <= now, except `MN1`, which uses next calendar month. Forming candles are marked `completed=false`.
- `app/services/candle_cache.py::CandleCache` is **not** a history cache. It stores one latest completed candle per `(symbol, timeframe)` for WebSocket snapshots, in memory only.
- `MarketContextEngine._series()` has a request-local TTL cache keyed by `(symbol, timeframe, lookback)` (30 seconds default) with per-key single-flight locks. It does not persist and is not shared across processes.
- `GET /api/v1/candles/{symbol}` currently always calls MT5; it has a strict `CandleCollection` response model.
- `HistoryLimiter` provides per-client 30/minute budgets and a global semaphore (default 2). Candle, tick, market context, snapshot, and reliability endpoints acquire it; collector polling does not.
- There is no in-flight dedupe across simultaneous REST requests and no gap repair.

### 2.3 Config, API, WebSocket, and tests

- `Settings` is a Pydantic model with grouped fields and a single `@model_validator(mode="after")`; new `HISTORY_*` settings will follow that pattern.
- REST routes live under `/api/v1`, are kebab-case, router-level authenticated where appropriate, and return `ok()` envelopes with request IDs.
- New history routes should use prefix `/history` and router-level `Depends(require_api_key)`.
- WebSocket `/ws/market` already has bounded queues/auth/origin checks and candle subscriptions. Phase 21 needs no new WebSocket action: reliable delivery of repaired history is via REST endpoints; existing candle streaming remains unchanged.
- Test suite has 234 collected cases using mocked `FakeMT5`; no live broker validation is claimed.
- `tests/conftest.py` gives each app-based test a temporary SQLite database and sets `APP_ENV=test`, `API_KEY=test-api-key`, `DISABLE_BACKGROUND=true`.
- Alignment tests already check README, `.env.example`, and examples for API-key safety. Phase 21 must keep those checks passing and add its own alignment guard.
- Phase 20 has an architecture guard asserting no new database model class name contains `Reliability`; new Phase 21 model names will not violate it.

### 2.4 What can be reused

- SQLite engine/session factory and `Base.metadata`.
- `ServiceEvent` diagnostics via `record_event()` for migration/repair/maintenance events.
- `CandleService` for validated, normalized, bounded MT5 history.
- `BrokerClock` and `DataValidator` for time and OHLC correctness.
- Phase 20 `detect_candle_gaps()` and `settings_to_params()` for deterministic gap classification with active UTC windows and weekend handling.
- `HistoryLimiter` for REST and repair-request rate control.
- Existing `AppContext`, lifespan wiring, auth, envelope, request IDs, and error handlers.

### 2.5 Missing functionality

- No persistent OHLC history, unique `(symbol,timeframe,epoch)` constraint, history indexes, or coverage metadata.
- No cache-first retrieval, incremental update, or cross-request fetch dedupe.
- No persisted gap records, repair statuses, repair jobs, retries, cooldowns, or bounded repair queue.
- No cache coverage, gap, repair, or cache statistics endpoints.
- No safe migration marker or documented backup/recovery procedure.

---

## 3. Proposed architecture

Add an additive package:

```text
app/history/
├── __init__.py       # public exports
├── common.py         # validation, dedupe, epoch helpers, metadata helpers
├── repository.py     # bounded SQLite reads/writes for candles, gaps, jobs, stats
└── service.py        # cache-first retrieval, dedupe, gaps, repair queue, maintenance
```

Add:

- `app/schemas/history.py` for request/response contracts.
- `app/api/history.py` for new authenticated REST routes.
- `app/database/migrations.py` for idempotent schema versioning.
- New ORM models in `app/database/models.py`.

Wiring:

- `app/database/session.py` calls `ensure_history_schema()` after `create_all()`.
- `app/dependencies.py::AppContext` gains `history: Any`.
- `app/main.py` constructs `HistoricalDataService(...)` after `CandleService` and before context/snapshot engines, attaches it to `AppContext`, and starts/stops its bounded repair worker with the existing background lifecycle.
- `app/api/router.py` includes the new history router.
- `app/api/candles.py` delegates retrieval to the history service but returns the original `CandleCollection` shape unchanged.
- `MarketContextEngine` gains an optional `history` collaborator so Phase 18, 19, and 20 series requests can reuse the same cache without circular imports.
- `MarketCollector` gains an optional `history` collaborator so newly completed streamed candles can be persisted best-effort without another polling loop.

No reliability module calls MT5 directly. No history module imports MetaTrader5 directly.

---

## 4. Storage design

### 4.1 `historical_candles`

Columns:

- `id` integer primary key;
- `symbol` string, broker-native symbol, not normalized;
- `timeframe` string, normalized token;
- `epoch` integer UTC candle open epoch in seconds;
- `open`, `high`, `low`, `close` floats preserving broker precision;
- `tick_volume` integer, `real_volume` integer nullable, `spread` integer;
- `completed` boolean, explicit forming/completed state;
- `source` string (`mt5`, `stream`), never fabricated;
- `retrieved_at`, `verified_at` UTC datetimes;
- `quality_status` string (`OK`, `WARNING`, `REJECTED` — rejected rows are not stored).

Constraints/indexes:

- unique `(symbol, timeframe, epoch)`;
- index `(symbol, timeframe, epoch)` for range scans;
- indexes on `symbol`, `timeframe`, and `epoch` for filters and retention.

### 4.2 `history_gaps`

Columns:

- `id`, `symbol`, `timeframe`, `gap_start`, `gap_end`;
- `expected_count`, `missing_count`;
- `severity`, `classification`, `status`;
- `detected_at`, `repaired_at`, `attempts`, `last_error`, `details` JSON.

Unique key: `(symbol, timeframe, gap_start, gap_end)`. Indexes on `(symbol,timeframe,status)` and `(status,severity)`.

Statuses: `PENDING`, `IN_PROGRESS`, `REPAIRED`, `PARTIALLY_REPAIRED`, `UNRESOLVED`, `FAILED`, `SKIPPED`.

### 4.3 `history_repair_jobs`

Columns:

- `id` UUID string primary key;
- `symbol`, `timeframe`, `start_epoch`, `end_epoch`;
- `status`, `priority`, `requested_at`, `started_at`, `updated_at`, `completed_at`;
- `fetched_count`, `stored_count`, `rejected_count`, `attempts`;
- `next_attempt_at` nullable epoch for cooldown;
- `error` sanitized text, `details` JSON.

Indexes on `(status,priority)`, `(symbol,timeframe,status)`, and `requested_at`.

### 4.4 `schema_migrations`

Columns: `version` primary key, `applied_at` datetime. Version `2026-11-28-history-v1` marks the Phase 21 additive schema.

---

## 5. Migration strategy

1. Keep `Base.metadata.create_all()` for new table/index creation; it never drops or alters existing data.
2. Call `ensure_history_schema(engine)` to insert the version marker only if absent. Re-running is a no-op.
3. No destructive cleanup, `DROP TABLE`, `VACUUM`, or column removal.
4. Document a pre-upgrade backup: stop the API and copy `data/market_data.db`.
5. Test migration preservation by creating an old-style DB with a `service_events` row, running initialization twice, and confirming the row survives and the version marker exists once.
6. Failures are recorded as `ServiceEvent(kind="history_migration")`; startup does not delete data on migration failure.

---

## 6. Cache-first retrieval strategy

`HistoricalDataService.retrieve(...)` returns both a compatibility result and metadata:

1. Validate/normalize timeframe and symbol via existing services.
2. Resolve requested count/range and enforce `HISTORY_FETCH_MAX_CANDLES` and `MAX_CANDLE_RANGE_DAYS`.
3. Read bounded cached range via indexed query.
4. Determine completeness:
   - recent mode: enough cached candles and newest epoch within `HISTORY_CACHE_FRESHNESS_SECONDS`;
   - range mode: no unexplained gaps per Phase 20 detector.
5. On full hit, return cached rows in chronological order; no MT5 call.
6. On miss/partial hit, fetch only the needed bounded range through `CandleService`, using `info` when supplied by callers.
7. Validate incoming candles; persist valid rows with upsert; never mutate OHLC to force validity.
8. Re-read cache and return the requested slice.
9. If MT5 fails but cached data exists, return cached data with a warning in metadata; if cache is empty, preserve existing error behavior.
10. Metadata includes `data_source` (`CACHE`, `MT5`, `MIXED`), `cache_hit`, `cache_hit_ratio`, `coverage`, `gap_status`, `fetch_occurred`, `fetch_duration_seconds`, `cached_at`, and counts.

Existing `/api/v1/candles/{symbol}` returns only the original five fields so strict clients and tests are unaffected. New `/api/v1/history/candles/{symbol}` exposes the same candles plus metadata.

---

## 7. Incremental updates and corrections

- Store both completed and forming candles; forming status is explicit and may be revised later.
- Upsert uses the unique key; when MT5 returns a corrected completed candle, the row is updated, `verified_at` is refreshed, and a correction diagnostic is recorded.
- Rejected invalid rows are counted in metadata and job counters, never written.
- `MarketCollector` persists newly completed candles using the existing epoch dedupe, so stream updates are incremental.
- No historical gap repair mutates the request path synchronously.

---

## 8. Gap detection and repair

Detection:

- Use Phase 20 `detect_candle_gaps()` with `settings_to_params(settings)`.
- Weekend and outside-active-window gaps are `INFO`/`SKIPPED`, not repair candidates.
- Suspicious gaps become persisted rows with severity and `PENDING` status.
- Session/holiday awareness remains approximate; unknown-session gaps are conservative `POTENTIAL_GAP` candidates.

Repair:

1. Validate requested symbol/timeframe/range and candle count.
2. Reject duplicate active jobs for the same key/range.
3. Create a bounded job row and enqueue by deterministic priority.
4. A single bounded worker processes jobs; tests can drive `process_repair_queue_once()` when `DISABLE_BACKGROUND=true`.
5. Fetch through `CandleService`, validate, dedupe, upsert, recalculate coverage, and recheck the gap.
6. Status transitions: `PENDING` → `IN_PROGRESS` → `REPAIRED` / `PARTIALLY_REPAIRED` / `UNRESOLVED` / `FAILED` / `SKIPPED`.
7. Retries are bounded by `HISTORY_REPAIR_MAX_RETRIES` with `HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS`; no infinite loops.
8. No repair job downloads more than `HISTORY_REPAIR_MAX_CANDLES`.

Priority is deterministic: requested symbol/timeframe match, gap size, request frequency, and age. No AI, no elaborate scheduler, no per-symbol worker.

---

## 9. Concurrency and deduplication

- REST history calls remain rate-limited by `HistoryLimiter`.
- Synchronous fetches use a keyed in-flight registry with an owner/waiter pattern; waiters re-read cache after a bounded wait instead of issuing duplicate MT5 calls.
- Failed fetches always clear the in-flight key; no permanent lock.
- SQLite writes use short transactions and `INSERT ... ON CONFLICT DO UPDATE` for atomic dedupe.
- Repair queue is bounded (`HISTORY_REPAIR_QUEUE_MAX`) with a fixed worker count (`HISTORY_REPAIR_MAX_CONCURRENT`); full queues return `SKIPPED`, never block the request.
- No distributed lock or external queue is introduced.

---

## 10. API changes

New protected endpoints under `/api/v1/history`:

- `GET /cache/coverage?symbol=&timeframe=`
- `GET /gaps?symbol=&timeframe=&status=&severity=&limit=`
- `POST /repair` with bounded `symbol`, `timeframe`, `start`, `end`
- `GET /repair/{job_id}`
- `GET /cache/stats`
- `GET /candles/{symbol}` with cache metadata

All use existing auth, request IDs, envelopes, error handlers, and limiter. New routes are additive; no existing route signature or response schema changes.

---

## 11. Configuration

New `HISTORY_*` settings with safe defaults:

- `HISTORY_CACHE_ENABLED=true`
- `HISTORY_CACHE_MAX_CANDLES_PER_SERIES=20000`
- `HISTORY_CACHE_MAX_TOTAL_CANDLES=200000`
- `HISTORY_CACHE_FRESHNESS_SECONDS=60`
- `HISTORY_CACHE_RETENTION_DAYS=0` (unlimited by default)
- `HISTORY_FETCH_MAX_CANDLES=1000`
- `HISTORY_FETCH_WAIT_SECONDS=5`
- `HISTORY_REPAIR_MAX_CANDLES=1000`
- `HISTORY_REPAIR_MAX_RETRIES=3`
- `HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS=60`
- `HISTORY_REPAIR_MAX_CONCURRENT=1`
- `HISTORY_REPAIR_QUEUE_MAX=64`
- `HISTORY_GAP_SCAN_LIMIT=500`

Validation ensures fetch and repair caps do not exceed `MAX_CANDLE_LIMIT`, per-series does not exceed total, and concurrency does not exceed queue capacity.

---

## 12. Performance and storage considerations

- All common queries are indexed and bounded by `limit`.
- Bulk upserts use single transactions; no per-candle commit.
- Blocking SQLite and MT5 work runs in worker threads; no event-loop blocking.
- Retention is disabled by default. When enabled, cleanup is indexed, bounded, logged, and never runs during active history repair unless explicitly configured.
- No Redis, PostgreSQL, Alembic, vacuum, or large task queue dependency is added.
- Cache statistics are derived from indexed `COUNT`/`MIN`/`MAX` queries with bounded scan limits.

---

## 13. Tests

Planned test groups:

- **Schema/migration:** initialization, idempotency, existing data preservation, unique constraint, indexes, bulk insert, rollback.
- **Repository:** upsert/dedupe/correction, range reads, coverage, gap and job CRUD, stats, dry-run maintenance.
- **Retrieval:** full hit, partial hit, miss, empty cache, stale cache, MT5 failure, empty broker response, invalid symbol/timeframe, chronological order, metadata.
- **Gaps/repair:** missing candles, multiple gaps, weekend/session suppression, duplicate/out-of-order input, successful/partial/unresolved/failed repair, retry exhaustion, cooldown, duplicate request, queue cap, invalid range.
- **API:** auth, request IDs, envelope, backward compatibility, filters, repair submission/status, error handling, docs/env/example alignment.
- **Performance/concurrency:** bounded queries, in-flight dedupe, bounded queue, storage caps.

All tests use mocked MT5. No live broker history claim will be made.

---

## 14. Risks and mitigations

- **Risk:** cache changes existing `/candles` behavior. **Mitigation:** preserve result schema exactly and fall back to MT5 on incomplete/stale cache.
- **Risk:** stale forming candles. **Mitigation:** explicit `completed` flag plus freshness window and revision via upsert.
- **Risk:** database growth. **Mitigation:** bounded defaults, optional indexed retention, stats/dry-run diagnostics.
- **Risk:** repair overwhelms terminal. **Mitigation:** one default worker, bounded queue/range/retries, cooldown, all MT5 calls serialized.
- **Risk:** SQLite lock contention. **Mitigation:** short transactions, worker-thread execution, conflict upserts, no vacuum.
- **Risk:** false gap alerts. **Mitigation:** Phase 20 weekend/active-window classification and conservative UNKNOWN handling.
- **Risk:** regressions in Phases 18–20. **Mitigation:** optional collaborator injection, raw MT5 result preserved, full regression suite.

---

## 15. Explicit non-goals

- No tick persistence.
- No trade execution or signal generation.
- No Phase 22 work.
- No live MT5/broker validation claim.
- No fabricated/interpolated candles.
- No new database engine or external queue.
- No breaking change to public `/health`, `/status`, or existing candle responses.
