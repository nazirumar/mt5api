# Phase 21 — Historical Cache, Candle Gap Repair & Data Recovery

## 1. Overview

Phase 21 adds a persistent, cache-first historical candle layer to the existing API. It is additive: the original FastAPI routes, SQLite database, serialized MT5 connection, broker clock, auth, and response envelopes are unchanged. No second connector, collector, database, or worker-per-symbol is created.

The service remains read-only. It never places trades and never fabricates or interpolates candles. MT5 history remains the source of truth; SQLite is a bounded performance copy with explicit coverage metadata.

---

## 2. Migration and backup

Phase 21 adds tables through SQLAlchemy `create_all()` and records version `2026-11-28-history-v1` in `schema_migrations`. Re-running startup is a no-op. Existing tables and rows are never dropped, reset, vacuumed, or rewritten.

Before upgrading a real installation:

```powershell
# Stop the API first
powershell -File scripts\stop_api.ps1
Copy-Item data\market_data.db data\market_data.db.backup-before-phase21
powershell -File scripts\start_api.ps1
```

Migration diagnostics are written to `service_events` with `kind="history_migration"`. A failed migration is reported by type only and does not delete data.

---

## 3. Database schema

### `historical_candles`

- Unique `(symbol, timeframe, epoch)`.
- Indexes: `(symbol, timeframe, epoch)`, `symbol`, `timeframe`, `epoch`.
- Fields: broker-native `symbol`, normalized `timeframe`, UTC `epoch`, OHLC, `tick_volume`, `real_volume`, `spread`, explicit `completed`, `source`, `retrieved_at`, `verified_at`, `quality_status`.
- Prices are stored as floats without extra rounding, preserving broker precision already normalized by `BrokerClock`.
- Forming candles are stored with `completed=false` and can be revised by a later verified MT5 response.

### `history_gaps`

- Unique `(symbol, timeframe, gap_start, gap_end)`.
- Fields: expected/missing counts, severity, classification, status, detection/repair timestamps, attempts, sanitized error, and JSON details.
- Statuses: `PENDING`, `IN_PROGRESS`, `REPAIRED`, `PARTIALLY_REPAIRED`, `UNRESOLVED`, `FAILED`, `SKIPPED`.

### `history_repair_jobs`

- UUID job ID, symbol, timeframe, UTC range, status, deterministic priority, timestamps, counters, retry cooldown, sanitized error, and JSON details.
- Indexes support status/priority, symbol/timeframe/status, and request time.

### `schema_migrations`

- One row per additive version; `2026-11-28-history-v1` marks Phase 21.

Ticks are intentionally not persisted.

---

## 4. Cache-first retrieval

`GET /api/v1/candles/{symbol}` remains the compatibility endpoint and returns the original five-field payload. It now delegates internally to the history service:

1. Validate timeframe, symbol (through the existing MT5 services), limit, and range.
2. Read a bounded indexed cached slice.
3. Recent mode is a hit when enough candles exist and the newest epoch is within `HISTORY_CACHE_FRESHNESS_SECONDS + timeframe duration`.
4. Range mode is a hit when the cached slice covers the expected count with no suspicious gaps.
5. On miss, fetch only the needed bounded range through `CandleService.get_candles()`.
6. Validate, deduplicate, and upsert valid candles; rejected rows are counted, never altered.
7. Re-read the cache and return chronological candles.
8. If MT5 fails but cached data exists, cached data is returned with a warning in detailed metadata. Empty cache preserves the original error behavior.

`GET /api/v1/history/candles/{symbol}` returns the same candles plus metadata:

- `data.result` — compatibility candle collection;
- `data.metadata` — `data_source` (`CACHE`, `MT5`, `MIXED`), `cache_hit`, `cache_hit_ratio`, `coverage`, `gap_status`, `fetch_occurred`, `fetch_duration_seconds`, `cache_updated_at`, `duplicate_candles`, `candles_reordered`, counts, and warnings.

Phases 18, 19, and 20 reuse the cache through an optional `MarketContextEngine` collaborator. Their existing response shapes and fallback behavior are unchanged.

---

## 5. Coverage

`GET /api/v1/history/cache/coverage` reports per symbol/timeframe:

- earliest/latest cached candle and epoch;
- cached candle count;
- last update, last successful verification, and cache age;
- `coverage_status`: `COMPLETE`, `PARTIAL`, `GAPS_DETECTED`, `EMPTY`, or `UNKNOWN`;
- expected coverage description;
- suspicious missing intervals;
- data-quality summary.

`COMPLETE` always means complete **within the cached range**, never the entire instrument history. The first cached candle is not assumed to be the broker's first available candle.

---

## 6. Incremental updates and corrections

- Completed streamed candles are persisted by the existing collector after its epoch dedupe.
- REST fetches upsert by `(symbol, timeframe, epoch)`.
- If verified MT5 history differs from a cached row, the row is updated, `verified_at` is refreshed, and a correction count is reported. Only verified MT5 data may correct a row.
- Forming candles remain explicitly marked and may be revised when completed data arrives.
- No cache row is ever synthesized to fill a gap.

---

## 7. Gap detection

Detection reuses Phase 20's deterministic `detect_candle_gaps()` with the configured DQ settings:

- gaps overlapping weekends or entirely outside configured active UTC windows are `INFO` / `EXPECTED` and stored with status `SKIPPED`;
- unexplained gaps are `POTENTIAL_GAP`, graded `LOW`–`CRITICAL`, and stored with status `PENDING`;
- unknown session information is treated conservatively rather than as proof of missing data;
- duplicate/out-of-order inputs are normalized before detection and reported by validation, not silently rewritten.

`GET /api/v1/history/gaps` supports `symbol`, `timeframe`, `status`, `severity`, and `limit` filters.

---

## 8. Gap repair

`POST /api/v1/history/repair` accepts a bounded JSON body:

```json
{
  "symbol": "EURUSDm",
  "timeframe": "M5",
  "start": "2026-01-05T00:00:00Z",
  "end": "2026-01-05T06:00:00Z"
}
```

The request:

- validates symbol syntax, timeframe, range order, and range size;
- rejects ranges above `HISTORY_REPAIR_MAX_CANDLES`;
- deduplicates against active jobs for the same key/range;
- charges one `HistoryLimiter` slot;
- creates a job and enqueues it without waiting for MT5 work.

A bounded worker processes jobs in deterministic priority order. Priority considers recent requests for the symbol/timeframe, gap span, and request frequency; older pending jobs win ties so no job starves.

Lifecycle:

```text
PENDING → IN_PROGRESS → REPAIRED | PARTIALLY_REPAIRED | UNRESOLVED | FAILED | SKIPPED
```

- `REPAIRED` — expected candles were returned and stored.
- `PARTIALLY_REPAIRED` — some candles were returned; remaining gaps stay visible.
- `UNRESOLVED` — MT5 supplied no usable candles after bounded retries.
- `FAILED` — repeated fetch errors after retry exhaustion.
- `SKIPPED` — duplicate active job or full queue.

Retries are capped by `HISTORY_REPAIR_MAX_RETRIES` with exponentially increasing cooldown based on `HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS`. Every fetch goes through the serialized MT5 connection manager.

`GET /api/v1/history/repair/{job_id}` returns sanitized counters, timestamps, status, and error text.

---

## 9. Storage management

- `HISTORY_CACHE_RETENTION_DAYS=0` disables automatic deletion. Existing history is never removed by default.
- When enabled, cleanup is bounded, indexed, logged, and performed in short transactions. It is not run during active market polling.
- `GET /api/v1/history/cache/stats?dry_run=true` reports candidates without deleting. `dry_run=false` executes the same bounded policy.
- No vacuum or database rebuild is performed.

---

## 10. Configuration

| Setting | Default | Meaning |
|---|---:|---|
| `HISTORY_CACHE_ENABLED` | `true` | Enable persistent cache and repair |
| `HISTORY_CACHE_MAX_CANDLES_PER_SERIES` | `20000` | Per symbol/timeframe cap |
| `HISTORY_CACHE_MAX_TOTAL_CANDLES` | `200000` | Total cache cap |
| `HISTORY_CACHE_FRESHNESS_SECONDS` | `60` | Recent-cache freshness window |
| `HISTORY_CACHE_RETENTION_DAYS` | `0` | `0` = unlimited retention |
| `HISTORY_FETCH_MAX_CANDLES` | `1000` | Max candles per MT5 history fetch |
| `HISTORY_FETCH_WAIT_SECONDS` | `5` | In-flight dedupe wait |
| `HISTORY_REPAIR_MAX_CANDLES` | `1000` | Max candles per repair job |
| `HISTORY_REPAIR_MAX_RETRIES` | `3` | Retry limit |
| `HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS` | `60` | Base cooldown |
| `HISTORY_REPAIR_MAX_CONCURRENT` | `1` | Fixed repair workers |
| `HISTORY_REPAIR_QUEUE_MAX` | `64` | Bounded repair queue |
| `HISTORY_GAP_SCAN_LIMIT` | `500` | Max candles scanned per gap check |

Validation prevents repair/fetch caps from exceeding `MAX_CANDLE_LIMIT` and per-series caps from exceeding the total cap.

---

## 11. API endpoints

All endpoints require `X-API-Key`, return the standard envelope, and preserve request IDs.

```text
GET  /api/v1/candles/{symbol}                 # compatibility, unchanged response
GET  /api/v1/history/candles/{symbol}         # candles + cache metadata
GET  /api/v1/history/cache/coverage
GET  /api/v1/history/cache/stats
GET  /api/v1/history/gaps
POST /api/v1/history/repair
GET  /api/v1/history/repair/{job_id}
```

---

## 12. Client examples

### curl

```bash
# Historical candles with cache metadata
curl -H "X-API-Key: $MT5_API_KEY" \
  "https://mt5.nazbeen.test/api/v1/history/candles/EURUSDm?timeframe=M5&start=2026-01-05T00:00:00Z&end=2026-01-05T06:00:00Z"

# Coverage
curl -H "X-API-Key: $MT5_API_KEY" \
  "https://mt5.nazbeen.test/api/v1/history/cache/coverage?symbol=EURUSDm&timeframe=M5"

# Gaps
curl -H "X-API-Key: $MT5_API_KEY" \
  "https://mt5.nazbeen.test/api/v1/history/gaps?symbol=EURUSDm&status=PENDING"

# Repair request
curl -X POST -H "X-API-Key: $MT5_API_KEY" -H "Content-Type: application/json" \
  -d '{"symbol":"EURUSDm","timeframe":"M5","start":"2026-01-05T00:00:00Z","end":"2026-01-05T06:00:00Z"}' \
  "https://mt5.nazbeen.test/api/v1/history/repair"

# Repair status
curl -H "X-API-Key: $MT5_API_KEY" \
  "https://mt5.nazbeen.test/api/v1/history/repair/JOB_ID"
```

### Python (server-side)

```python
import os
import requests

BASE = "https://mt5.nazbeen.test/api/v1"
HEADERS = {"X-API-Key": os.environ["MT5_API_KEY"]}

response = requests.get(
    f"{BASE}/history/candles/EURUSDm",
    headers=HEADERS,
    params={
        "timeframe": "M5",
        "start": "2026-01-05T00:00:00Z",
        "end": "2026-01-05T06:00:00Z",
    },
    timeout=30,
)
response.raise_for_status()
payload = response.json()["data"]
print(payload["metadata"]["data_source"], len(payload["result"]["candles"]))

job = requests.post(
    f"{BASE}/history/repair",
    headers=HEADERS,
    json={
        "symbol": "EURUSDm",
        "timeframe": "M5",
        "start": "2026-01-05T00:00:00Z",
        "end": "2026-01-05T06:00:00Z",
    },
    timeout=30,
).json()["data"]["job"]
print(requests.get(f"{BASE}/history/repair/{job['job_id']}", headers=HEADERS, timeout=30).json())
```

### JavaScript (server-side only)

```js
const API_KEY = process.env.MT5_API_KEY; // never NEXT_PUBLIC_*
const BASE = "https://mt5.nazbeen.test/api/v1";

async function get(path, params) {
  const url = new URL(BASE + path);
  Object.entries(params ?? {}).forEach(([k, v]) => url.searchParams.set(k, String(v)));
  const res = await fetch(url, { headers: { "X-API-Key": API_KEY } });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()).data;
}

const coverage = await get("/history/cache/coverage", { symbol: "EURUSDm", timeframe: "M5" });
const gaps = await get("/history/gaps", { symbol: "EURUSDm", status: "PENDING" });
console.log(coverage, gaps);
```

Never place API keys in browser bundles or `NEXT_PUBLIC_*` variables.

---

## 13. Performance

- Common reads use the `(symbol, timeframe, epoch)` index and bounded limits.
- Writes are bulk upserts in one short transaction; no per-candle commit.
- MT5 and SQLite work runs in worker threads, never on the event loop.
- In-flight dedupe prevents simultaneous identical history fetches.
- One repair worker and a bounded queue protect the terminal.
- Storage caps and optional retention prevent unbounded growth on an i3/8GB Windows machine.

---

## 14. Troubleshooting

| Symptom | Check |
|---|---|
| `data_source: CACHE` with old candles | `HISTORY_CACHE_FRESHNESS_SECONDS`, `cache_updated_at` |
| `UNRESOLVED` repair | Broker may not provide that history; check job error and gap details |
| `SKIPPED` repair | Duplicate active job or full queue; retry later |
| Many `GAPS_DETECTED` | Review `DQ_ACTIVE_UTC_WINDOWS`; weekends/quiet hours should be `EXPECTED` |
| Database growth | `GET /history/cache/stats?dry_run=true`, then configure retention deliberately |
| Rate limited | `HISTORY_RATE_LIMIT_PER_MINUTE`; wait `retry_after_seconds` |

---

## 15. Limitations

- Broker session/holiday calendars are not verified; unknown gaps remain conservative `POTENTIAL_GAP`.
- `MAX_CANDLE_RANGE_DAYS` and `HISTORY_*` caps still apply; very old or huge ranges require smaller requests.
- No historical data is fabricated, interpolated, or repaired from non-MT5 sources.
- Broker corrections are only detected when the broker returns a revised candle.
- Tests use mocked MT5; no live broker history validation is claimed.
- Phase 21 does not implement tick persistence, trading, or Phase 22 features.

---

## 16. Verification

Recorded verification is included in the final report. Tests use `FakeMT5` and temporary SQLite databases. Run:

```text
.venv\Scripts\python.exe -m pytest -q tests/test_phase21_*.py
.venv\Scripts\python.exe -m pytest -q
python -m compileall -q app scripts tests examples
git diff --check
```
