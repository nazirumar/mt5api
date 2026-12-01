# Phase 20 — Data Quality & Feed Reliability Engine

Phase 20 adds a deterministic, read-only reliability layer to the existing Nazbeen MT5 Market Data API. It evaluates feed lifecycle state, quote freshness, frozen-feed conditions, candle integrity and continuity, price/spread anomalies, and a transparent quality score. It is additive: Phases 17, 18, and 19 endpoints and response meanings are unchanged.

No AI/LLM validation, trading logic, Phase 21 gap repair, new MT5 connector, second collector, new polling loop, or new database is introduced. All MT5 reads still occur through `MT5ConnectionManager.call()` inside existing services. Longitudinal state is bounded in memory; only reliability transitions are persisted in the existing `ServiceEvent` table.

> Reliability grades describe the usability of market data. They are not BUY/SELL signals, win probabilities, predictions, or expected trade outcomes.

## 1. Endpoints

All three endpoints require the API key in the configured header (default `X-API-Key`), use the standard response envelope, and propagate the request ID. REST clients must not use `?api_key=`; that compatibility parameter is WebSocket-only.

```text
GET /api/v1/market/feed-health
GET /api/v1/market/quality/{symbol}
GET /api/v1/market/reliability/events
```

```powershell
curl.exe -s -H "X-API-Key: $env:API_KEY" `
  "http://127.0.0.1:8080/api/v1/market/feed-health"
curl.exe -s -H "X-API-Key: $env:API_KEY" `
  "http://127.0.0.1:8080/api/v1/market/quality/EURUSDm?timeframe=M5&lookback=100"
curl.exe -s -H "X-API-Key: $env:API_KEY" `
  "http://127.0.0.1:8080/api/v1/market/reliability/events?limit=50&event_type=quote_stale"
```

### 1.1 `GET /api/v1/market/feed-health`

Returns global reliability state:

- `status`: `HEALTHY`, `DEGRADED`, `DOWN`, or `UNKNOWN`;
- `lifecycle_state`: `INITIALIZING`, `CONNECTING`, `CONNECTED`, `HEALTHY`, `DEGRADED`, `RECONNECTING`, `DISCONNECTED`, or `ERROR`;
- `mt5`: initialized/connected/last success/reconnect attempts;
- `collector`: running state, poll count, last poll, last error;
- `feed_activity`: tracked symbols, frozen-feed result, bounded per-symbol ages;
- `recovery`: recovery state, interruptions, last reconnect, uptime;
- `open_issues`, `quality`, `broker_clock`, `warnings`, `disclaimer`.

A connected terminal with stale, frozen, or unavailable observations is `DEGRADED`, never `HEALTHY`. One inactive symbol does not force `DOWN`; global status combines connection state, collector state, fresh quotes, and critical issues.

### 1.2 `GET /api/v1/market/quality/{symbol}`

| Parameter | Default | Validation | Purpose |
|---|---|---|---|
| `timeframe` | `DQ_DEFAULT_TIMEFRAME` (`M5`) | MT5 timeframe token | Candle series used for integrity/gap/ATR checks. |
| `lookback` | `DQ_MAX_LOOKBACK` (`200`) | `1..DQ_MAX_LOOKBACK`; FastAPI caps at `2000` | Bounded completed-candle history. |
| `include_candle_checks` | `true` | boolean | Include integrity, continuity/gaps, and ATR context. |
| `include_quote_checks` | `true` | boolean | Include freshness and quote validity checks. |
| `include_spread_checks` | `true` | boolean | Include Phase 18 spread classification plus bounded rolling statistics. |

The response contains `quote`, `freshness`, `validation`, `candle_integrity`, `candle_gaps`, `spread`, `tracker`, `quality`, `warnings`, `missing_data`, `disclaimer`, and `meta`. One `HistoryLimiter` slot covers the whole request. Unknown symbols return `404 SYMBOL_NOT_FOUND`; invalid timeframes return `400 INVALID_TIMEFRAME`.

### 1.3 `GET /api/v1/market/reliability/events`

Filters existing `ServiceEvent` rows with `kind="reliability"` by structured details:

- `limit` (bounded by `DQ_MAX_EVENT_QUERY_LIMIT`);
- `symbol`, `severity`, `event_type`, `status`;
- `start`, `end` (ISO UTC timestamp bounds).

Invalid `severity` or `status` values return `400 INVALID_REQUEST`. Events are transition-only: deduplicated by `(event_type, symbol, timeframe)` with a cooldown, and each recovery emits a matching event.

### 1.4 Additive diagnostics

Authenticated `/api/v1/ready` gains a `reliability` summary with tracked symbol count, recovery state, collector polls, open issue count, frozen status, and quality score. Public `/health` and `/status` field meanings are unchanged because Windows scripts consume them.

## 2. Observation flow

1. `MarketCollector._poll_quotes()` records each normalized quote in the bounded `ReliabilityTracker` after the cache update.
2. `MarketCollector._poll_candles()` records completed candle epochs and basic integrity flags after existing dedupe.
3. `ConnectionMonitor` records reconnect attempts; collector connection events feed terminal state transitions to the tracker.
4. The collector's existing 60-poll maintenance tick calls `ReliabilityEngine.evaluate()` for frozen/lifecycle transitions. No second polling loop is created.
5. REST quality requests use `MarketContextEngine` public accessors and one `HistoryLimiter` slot.
6. `ReliabilityEngine` derives global health, per-symbol quality, and event reports from tracker state plus existing service stats.
7. Diagnostic events are persisted with `record_event(kind="reliability")` and opt-in WebSocket frames are published through the existing subscription manager.

No reliability module calls MetaTrader5 directly.

## 3. Reliability checks

### 3.1 Feed lifecycle

The engine separates terminal/API connectivity from market-data usability:

- terminal initialized/connected from `MT5ConnectionManager`;
- collector poll state and consecutive failures;
- market data availability from a quote with valid bid/ask;
- quote observation advancement and value-change age.

States are limited to those supported by the current architecture: `INITIALIZING`, `CONNECTING`, `CONNECTED`, `HEALTHY`, `DEGRADED`, `RECONNECTING`, `DISCONNECTED`, and `ERROR`.

### 3.2 Quote freshness

Per symbol:

- `FRESH` — within the symbol-aware stale window;
- `STALE` — beyond stale, within expired;
- `EXPIRED` — beyond expired;
- `MISSING` — no quote or unavailable status;
- `UNKNOWN` — invalid timestamp or unusable input.

The report keeps three ages separate: broker quote timestamp age (`timestamp`), collector observation age (`received_at`/cache receipt), and time since bid/ask last changed. Profiles come from `DQ_FRESHNESS_PROFILES` (`PATTERN=stale:expired`); exact names beat longest glob, `DEFAULT` is required. Weekend and quiet UTC windows widen thresholds via multipliers.

Session awareness is approximate and **unverified**: broker trading hours are not exposed reliably enough by the current adapter. Holidays, maintenance windows, and unusual broker sessions are not inferred.

### 3.3 Frozen feed

Frozen detection requires evidence of halted observations, never a single unchanged price:

- no observation advances within `DQ_FROZEN_WINDOW_SECONDS` while activity is expected;
- all monitored symbols are simultaneously stale/expired;
- cached quotes remain while MT5 reports disconnected;
- collector failures exceed `DQ_FROZEN_MIN_OBSERVATIONS`;
- quote timestamps stop advancing while observations continue.

Quiet windows suppress false alarms when connectivity and collector activity are still healthy. Results include status, reason, detection time, duration, affected symbols, and recovery state. No repair is performed.

### 3.4 Candle integrity and continuity

Validation covers finite positive OHLC, `high >= max(open, close, low)`, `low <= min(open, close, high)`, valid UTC epochs, chronological order, duplicate epochs, future-dated candles beyond `DQ_FUTURE_TOLERANCE_SECONDS`, boundary alignment where deterministic, and `COMPLETED`/`FORMING`/`UNKNOWN` separation.

Gap detection compares consecutive epochs with the expected MT5 interval plus `DQ_CANDLE_GAP_TOLERANCE_SECONDS`. Weekend and configured quiet-window overlaps produce `likely_expected=True` with `INFO`. Unexplained gaps get `LOW`/`MEDIUM`/`HIGH`/`CRITICAL` severity from missing-interval multipliers. Holidays cannot be verified and are reported as `likely_expected=False` with a reason. There is no historical gap repair, backfill, or cache mutation.

### 3.5 Quote and price anomalies

Checks include bid/ask positivity, `bid <= ask`, nonnegative spread, finite values, timestamp plausibility, and future skew. Price jumps use `DQ_PRICE_JUMP_MIN_PCT` and a recent completed-candle ATR multiple (`DQ_PRICE_JUMP_ATR_MULTIPLIER`). Spread uses the Phase 18 `CONTEXT_SPREAD_*` thresholds plus bounded rolling average/median/max/deviation over `DQ_SPREAD_WINDOW` observations. Abnormal values are flagged with measured value, threshold, severity, and explanation; they are never discarded or rewritten by the API.

### 3.6 Quality score

```text
weighted_score = sum(weight_i * passed_i) / sum(weights_executed) * 100
coverage       = checks_executed / checks_required
final_score    = round(weighted_score * coverage)
```

Weights come from `DQ_QUALITY_WEIGHTS`. Critical failures (no MT5, missing quote, invalid OHLC, frozen feed, future timestamp beyond tolerance, crossed market, expired quote) force `UNUSABLE` regardless of the numeric score. Grades are `EXCELLENT`, `GOOD`, `FAIR`, `POOR`, and `UNUSABLE`, using the existing `CONTEXT_DATA_QUALITY_*` thresholds. Every report includes checks performed, passed/failed checks, warnings, missing data, affected symbols/timeframes, a score explanation, and the non-predictive disclaimer.

### 3.7 Events and recovery

Existing `ServiceEvent` rows are reused with `kind="reliability"` and structured details (`event_id`, `event_type`, `severity`, `symbol`, `timeframe`, `status`, `reason`, `details`, `recovery`, `request_id`). Deduplication is keyed by `(event_type, symbol, timeframe)` with `DQ_EVENT_COOLDOWN_SECONDS`. Open issues track `first_seen`, `last_seen`, and recovery time/duration; recovery emits a matching event. Retention pruning is bounded by `DQ_EVENT_RETENTION_HOURS`. No credentials, API keys, account logins, broker paths, or passwords are written to event details.

## 4. WebSocket reliability events

Reliability frames are opt-in, low-frequency, and authenticated:

```json
{"action": "subscribe_reliability"}
{"action": "unsubscribe_reliability"}
```

Authenticated clients then receive `reliability_event` frames with sanitized event details. Existing bounded queues (backpressure), origin checks, frame caps, client caps, heartbeats, and stale-client cleanup remain in effect. Quote/candle subscribers do not receive reliability frames unless they explicitly opt in.

## 5. Configuration

All Phase 20 settings are validated in `app/config.py` and documented in `.env.example`:

| Setting | Purpose |
|---|---|
| `DQ_DEFAULT_TIMEFRAME`, `DQ_MAX_LOOKBACK` | Bounded symbol-quality request defaults. |
| `DQ_FRESHNESS_PROFILES` | Symbol-aware stale:expired seconds. |
| `DQ_QUIET_FRESHNESS_MULTIPLIER`, `DQ_WEEKEND_FRESHNESS_MULTIPLIER`, `DQ_ACTIVE_UTC_WINDOWS` | Approximate session widening. |
| `DQ_FUTURE_TOLERANCE_SECONDS` | Allowed future timestamp skew. |
| `DQ_FROZEN_WINDOW_SECONDS`, `DQ_FROZEN_MIN_OBSERVATIONS`, `DQ_FROZEN_ALL_SYMBOLS_RATIO` | Frozen-feed detection. |
| `DQ_CANDLE_GAP_TOLERANCE_SECONDS`, `DQ_GAP_LOW/MEDIUM/HIGH_MULTIPLIER` | Gap detection/severity. |
| `DQ_PRICE_JUMP_MIN_PCT`, `DQ_PRICE_JUMP_ATR_MULTIPLIER` | Price anomaly thresholds. |
| `DQ_SPREAD_WINDOW` | Bounded spread statistics. |
| `DQ_MAX_OBSERVATIONS_PER_SYMBOL`, `DQ_MAX_TRACKED_SYMBOLS` | In-memory bounds. |
| `DQ_EVENT_COOLDOWN_SECONDS`, `DQ_EVENT_RETENTION_HOURS`, `DQ_MAX_EVENT_QUERY_LIMIT` | Event dedupe, retention, query bound. |
| `DQ_QUALITY_WEIGHTS` | Transparent score weights. |

`DISABLE_BACKGROUND=true` suppresses the collector/monitor loops for tests; it is documented in `.env.example` and should remain false in production.

## 6. Performance and limits

- No new polling loop, thread per symbol, or process.
- Bounded `deque`s and thread-safe locks cap tracker memory.
- Quote/candle observation happens inside existing collector calls.
- REST candle checks use bounded lookback and one history slot.
- Event writes are transition-only and deduplicated.
- WebSocket reliability messages are opt-in and low-frequency.
- Blocking MT5/SQLite calls stay off the event loop via `asyncio.to_thread`.
- No new runtime dependency.

## 7. Troubleshooting

| Symptom | Likely cause | Check / remedy |
|---|---|---|
| Feed health `status=UNKNOWN` | No symbol observations yet, e.g. `DISABLE_BACKGROUND=true` or collector not started | Confirm `DISABLE_BACKGROUND=false` in production; wait for at least one collector poll; inspect `collector.poll_count`. |
| Feed health `DEGRADED` while terminal connected | Stale or expired quotes, frozen feed, or open reliability issues | Read `feed_activity.frozen`, `open_issues`, and per-symbol ages; query `/reliability/events`. |
| Feed health `DOWN` | MT5 not initialized/connected, or all quotes frozen/expired | Check `/api/v1/connection` and the terminal login; verify `mt5.connected` and broker clock conversion. |
| Quality request returns `404 SYMBOL_NOT_FOUND` | Symbol requested by alias rather than broker-native name | Use the exact `name` from `/api/v1/symbols` (e.g. `EURUSDm`, not `EURUSD`). |
| Quality request returns 422 | Invalid timeframe, or `lookback` above configured maximum | Use MT5 tokens (`M1`, `M5`, `M15`, `H1`, ...) and `lookback <= DQ_MAX_LOOKBACK`. |
| Many `candle_gap` events | Real broker gaps, holiday sessions, or gaps caused by wrong timezone config | Check `likely_expected` and the configured broker clock; review `DQ_ACTIVE_UTC_WINDOWS`; holidays are not inferred. |
| Frequent `quote_stale` on quiet pairs | Freshness profile too tight for the instrument's liquidity | Widen that pattern in `DQ_FRESHNESS_PROFILES` or raise quiet/weekend multipliers. |
| Frozen feed reported during quiet hours | Observation window too aggressive | Increase `DQ_FROZEN_WINDOW_SECONDS`, or adjust `DQ_ACTIVE_UTC_WINDOWS`; never disable checks globally. |
| No reliability WebSocket frames | Client did not opt in or is unauthenticated | Send `{"action": "subscribe_reliability"}` after auth; check `has_reliability_subscribers` in authenticated `/api/v1/ready`. |
| Reliability events missing from query | Wrong filter or events aged out | Check `severity`/`status` casing, ISO `start`/`end` bounds, and `DQ_EVENT_RETENTION_HOURS`. |
| Unexpected `UNUSABLE` grade | Critical failure override regardless of numeric score | Inspect `critical_failures` and `checks` in the quality report. |

`DISABLE_BACKGROUND=true` is a test/development helper only: it suppresses the shared collector and monitor loops, so continuous observation and frozen detection are not exercised.

## 8. Limitations

- Approximate UTC windows are not verified broker hours; holiday and maintenance gaps cannot be reliably inferred.
- Frozen detection depends on collector observations; `DISABLE_BACKGROUND=true` limits continuous observation to explicitly driven calls.
- Phase 20 detects, records, and reports reliability issues; it does not repair gaps or recover cached quotes.
- The score is data reliability only and is not a trading signal or forecast.

## 9. Verification

All automated tests use mocked MT5 (`FakeMT5`). No live MT5 verification is claimed.

```powershell
.venv\Scripts\python.exe -m pytest -q
python -m compileall -q app scripts tests examples
git diff --check
node --experimental-strip-types --input-type=module -e "await import('./examples/nextjs_client.ts'); console.log('ok')"
```
