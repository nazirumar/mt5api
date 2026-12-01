# Phase 21 Final Report — Historical Cache, Candle Gap Repair & Data Recovery

## 1. Executive summary

Phase 21 is implemented and verified against mocked MT5 and temporary SQLite databases. It adds a persistent OHLC cache inside the existing SQLite database, cache-first retrieval, bounded gap detection, and bounded repair jobs. Existing REST and WebSocket contracts remain intact, the compatibility candle endpoint keeps its original response shape, and no live broker history validation is claimed.

Final status: **implementation complete and fully verified with mocked MT5**. No Phase 22 work was started.

## 2. Scope and constraints

The work was additive only:

- no rebuild of the existing service;
- no second MT5 connector;
- no new polling loop for candles;
- no trading or order placement;
- no changes that weaken API-key authentication, request-ID handling, or input validation;
- no PostgreSQL, Redis, Alembic, separate database, or worker-per-symbol;
- all persisted candles originate from real MT5 history or verified stream records; no fabricated, interpolated, or inferred candles are stored.

## 3. Repository audit

The pre-coding audit is recorded in `docs/PHASE_21_IMPLEMENTATION_PLAN.md`. It confirmed:

- SQLite is created in `app/database/session.py` via `Base.metadata.create_all()`;
- `CandleService.get_candles()` is the single existing MT5 history accessor;
- Phase 20 already provides `detect_candle_gaps()` and settings conversion helpers;
- the existing `/api/v1/candles/{symbol}` response schema must not change;
- repository tests use `FakeMT5` and per-test SQLite files.

## 4. Architecture

New additive modules:

- `app/history/common.py` — validation, deduplication, bounds, coverage helpers;
- `app/history/repository.py` — indexed SQLite reads/writes and job/gap CRUD;
- `app/history/service.py` — `HistoricalDataService` orchestration;
- `app/schemas/history.py` — repair request schema;
- `app/api/history.py` — protected REST router;
- `app/database/migrations.py` — idempotent schema marker.

`AppContext`, `app/main.py`, the compatibility candle endpoint, `MarketContextEngine`, and `MarketCollector` were wired with optional collaborators so prior behavior remains the fallback.

## 5. Schema and migration

Four additive tables were introduced:

- `historical_candles` with unique `(symbol, timeframe, epoch)` and indexes `ix_historical_candle_series` / `ix_historical_candle_epoch`;
- `history_gaps` for persisted classifications and repair state;
- `history_repair_jobs` for bounded, pollable jobs;
- `schema_migrations` with marker `2026-11-28-history-v1`.

`ensure_history_schema()` is idempotent and fail-soft, recording diagnostics through existing `service_events`.

## 6. Configuration

All settings are `HISTORY_*`, validated at startup, documented in `.env.example`, and exposed in the safe public config summary. Defaults include cache enabled, 20,000 candles per series, 200,000 total candles, 60-second freshness, retention disabled, 1,000-candle fetch/repair caps, 3 retries, a 60-second retry cooldown, one repair worker, a 64-job queue, and a 500-candle gap scan limit.

## 7. Cache-first retrieval

`HistoricalDataService.retrieve()` checks the indexed cache first. A recent-cache hit serves cached candles; a range request checks expected coverage and suspicious gaps. On a miss or stale cache it fetches through `CandleService`, validates records, stores only broker-returned candles, and returns a compatibility payload plus rich metadata. Broker failures fall back to cached data when available; otherwise the broker error is preserved.

## 8. Validation and no fabrication

`validate_candle_records()` rejects invalid timestamps, non-finite or non-positive OHLC values, invalid OHLC relationships, and future candles. It never repairs or invents OHLC values. Empty broker responses produce an empty result and no cache rows.

## 9. Coverage semantics

Coverage is explicitly scoped to the cached range, never the broker’s full history. Every coverage row reports `expected_coverage = "cached range only; not the instrument's full history"` so `COMPLETE` cannot be misread as complete broker history.

## 10. Gap detection

Phase 21 reuses Phase 20’s weekend- and active-window-aware `detect_candle_gaps()`. Suspicious gaps become `PENDING`; expected weekend gaps become `SKIPPED`. Gap scanning is bounded by `HISTORY_GAP_SCAN_LIMIT`.

## 11. Repair workflow

`POST /api/v1/history/repair` creates a sanitized, deduplicated job with deterministic priority. Repair reads real MT5 candles through `CandleService`, stores only validated broker records, marks gaps `REPAIRED` / `PARTIALLY_REPAIRED` / `UNRESOLVED`, and uses bounded retries with cooldown. With `DISABLE_BACKGROUND=true`, jobs remain pollable and can be driven explicitly with `process_repair_queue_once()`.

## 12. Concurrency and deduplication

Blocking SQLite and MT5 work runs in worker threads. In-flight fetches are deduplicated with an event/box keyed by symbol, timeframe, limit, and bounds. Repair uses a bounded `asyncio.Queue`, one worker by default, start/stop lifecycle control, and queue-cap rejection that marks new jobs `SKIPPED`.

## 13. REST API

New protected endpoints (all require `X-API-Key`):

- `GET /api/v1/history/cache/coverage`
- `GET /api/v1/history/gaps`
- `POST /api/v1/history/repair`
- `GET /api/v1/history/repair/{job_id}`
- `GET /api/v1/history/cache/stats`
- `GET /api/v1/history/candles/{symbol}`

The existing compatibility candle endpoint delegates internally but returns its original schema unchanged.

## 14. Compatibility preservation

Focused regression tests confirm the legacy candle schema, Phase 18 API behavior, and Phase 20 API behavior are unchanged. WebSocket contracts, authentication middleware, request IDs, and response envelopes were not modified incompatibly. The Phase 19 duplicate/out-of-order snapshot warnings were preserved by carrying `duplicate_candles` and `candles_reordered` through history retrieval metadata instead of dropping those observations when the history cache normalized the series.

## 15. Client and documentation updates

`README.md`, `.env.example`, `examples/python_client.py`, and `examples/nextjs_client.ts` were updated with Phase 21 features, settings, and examples. No browser-side API keys are used or documented. Methodology is recorded in `docs/PHASE_21_HISTORICAL_CACHE_AND_GAP_REPAIR.md`.

## 16. Tests added

- `tests/test_phase21_schema.py` — migration, constraints, indexes, config validation, docs/examples;
- `tests/test_phase21_service.py` — validation, repository idempotency/corrections, duplicate/reorder reporting for Phase 19 warning compatibility, cache hits/fallbacks/empty broker responses, stream ingestion, gap classification, coverage, repair lifecycle/retries/priority, maintenance, stats, worker/queue bounds;
- `tests/test_phase21_api.py` — authentication, envelopes, compatibility shape, invalid inputs, repair bounds, symbol sanitization, docs/examples.

## 17. Focused Phase 21 verification

Command:

```text
.venv\Scripts\python.exe -m pytest -q tests/test_phase21_schema.py tests/test_phase21_service.py tests/test_phase21_api.py
```

Result:

```text
40 passed, 1 warning in 123.14s (0:02:03)
```

The warning is the existing Starlette/httpx `TestClient` deprecation notice and is unrelated to Phase 21.

## 18. Targeted regression verification

Command:

```text
.venv\Scripts\python.exe -m pytest -q tests/test_candles.py tests/test_phase18_api.py tests/test_phase20_api.py
```

Result:

```text
26 passed, 1 warning in 128.55s (0:02:08)
```

## 19. Full-suite verification

Command:

```text
.venv\Scripts\python.exe -m pytest -q
```

Result:

```text
274 passed, 1 warning in 584.41s (0:09:44)
```

The pre-Phase-21 baseline was `234 passed, 1 warning in 375.06s (0:06:15)`. The increase includes Phase 20, Phase 21, and the new Phase 21 compatibility-regression test.

## 20. Static and client checks

Commands and results:

```text
python -m compileall -q app scripts tests examples
(no output; clean)
```

```text
git diff --check
(no errors; LF -> CRLF warnings only)
```

```text
node --experimental-strip-types -e "import('./examples/nextjs_client.ts').then(m => console.log('exports', Object.keys(m).length)).catch(e => { console.error(e); process.exit(1); })"
exports 16
```

Static checks were repeated after the final code/test edits and remained clean.

## 21. Limitations and validation honesty

- No live MT5 terminal or broker history was used for Phase 21 verification.
- All tests use `FakeMT5` and temporary SQLite databases.
- Broker holiday calendars are not verified; unknown gaps remain conservative and are never filled from non-MT5 sources.
- Broker corrections are detected only when the broker actually returns a revised candle.
- Very large or very old ranges remain bounded by `MAX_CANDLE_RANGE_DAYS` and `HISTORY_*` caps.
- Phase 21 does not implement tick persistence, trading, or Phase 22 features.

## 22. Git state and handoff

- Repository: `https://github.com/nazirumar/mt5api`
- Branch: `main`
- HEAD: `3d4d7f6 Add market context and multi-timeframe snapshot engines`
- Phase 20 and Phase 21 changes remain uncommitted, as requested.
- `.env` was not printed, modified for secrets, staged, or committed.
- No commit, push, or Phase 22 work was performed.
