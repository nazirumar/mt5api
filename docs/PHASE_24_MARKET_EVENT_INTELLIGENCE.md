# Phase 24 — Market Event Intelligence & Advanced Detection Engine

## Scope and safety

Phase 24 adds a **deterministic, read-only** market intelligence layer on top of the existing MT5 data/collector architecture. It detects structural and context events from real completed candles and known runtime state.

- **No trading**: no orders, no BUY/SELL/ENTRY/EXIT signals.
- **No fabrication**: events are emitted only from available candle/history data; insufficient data yields no event or low-confidence metadata.
- **Additive**: existing REST/WS contracts, alert delivery, history, context, reliability, and auth behavior are preserved.
- **Local-first**: same bind/auth/CORS model; intelligence endpoints require existing API key auth.

## Architecture

- `app/intelligence/engine.py` — `IntelligenceEngine`, in-memory bounded state + dedupe, evaluation hooks.
- `app/intelligence/repository.py` — SQLite persistence for intelligence events.
- `app/intelligence/common.py` — envelope/quality/dedupe helpers.
- `app/database/models.py` — additive `IntelligenceEvent`, `IntelligenceState`, `IntelligenceZone`.
- `app/database/migrations.py` — schema marker `2026-12-08-intelligence-v1`.
- `app/services/market_collector.py` — calls `intelligence_engine.on_candle(...)` on completed candle events (shared loop, no second poller).
- `app/services/subscription_manager.py` / `app/api/websocket.py` — opt-in intelligence WS subscriptions.
- `app/api/intelligence.py` — health/config/stats.
- `app/api/market_intelligence.py` — event and detector-focused read endpoints.

## Event envelope

```json
{
  "event_id": "uuid",
  "event_type": "market.structure.bos_bullish",
  "symbol": "EURUSDm",
  "timeframe": "M5",
  "timestamp": "2026-12-01T12:00:00Z",
  "data": {},
  "quality": {
    "detection_confidence": "MEDIUM",
    "market_data_quality": "HIGH",
    "reasons": []
  },
  "source": "Nazbeen MT5 Market Data API",
  "rule_id": "BOS_BULLISH_CLOSE"
}
```

## Implemented detectors (initial, deterministic)

| Area | Event types | Rule summary |
|---|---|---|
| Structure | `market.structure.swing_high`, `market.structure.swing_low`, `market.structure.bos_bullish`, `market.structure.bos_bearish`, `market.structure.state_changed` | Confirmed pivots via left/right bars; BOS on close/wick through last swing; state from last HH/HL/LH/LL. |
| FVG | `market.fvg.detected`, `market.fvg.mitigated` | 3-candle gap rule; mitigation when price fully revisits gap boundary. |
| Displacement | `market.displacement.detected` | Body >= ATR * multiplier and body/range >= 0.6. |
| Regime | `market.regime.changed` | Simple deterministic net-move/volatility ratio classification transitions. |
| Liquidity | `market.liquidity.equal_highs_detected`, `market.liquidity.equal_lows_detected`, `market.liquidity.sweep_high`, `market.liquidity.sweep_low` | Pivot equal-level tolerance and wick sweep with rejection close. |

## REST endpoints (authenticated)

- `GET /api/v1/intelligence/health`
- `GET /api/v1/intelligence/config`
- `GET /api/v1/intelligence/stats`
- `GET /api/v1/market/events`
- `GET /api/v1/market/events/{event_id}`
- `GET /api/v1/market/events/latest/{symbol}`
- `GET /api/v1/market/structure/{symbol}`
- `GET /api/v1/market/fvg/{symbol}`
- `GET /api/v1/market/liquidity/{symbol}`
- `GET /api/v1/market/regime/{symbol}`
- `GET /api/v1/market/displacement/{symbol}`

All use the existing `ok()` envelope and `require_api_key`.

## WebSocket (opt-in, additive)

Actions:
- `subscribe_intelligence`
- `unsubscribe_intelligence`

Acks:
- `intelligence_subscribed`
- `intelligence_unsubscribed`

Events are published as `{"type":"market.<...>", "data": <envelope>, "timestamp": ...}` to authenticated, opted-in clients only. Delivery is best-effort through bounded queues (same drop-oldest behavior as existing WS).

## Configuration

Added to `app/config.py` / `.env.example`:

```dotenv
INTELLIGENCE_ENABLED=true
INTELLIGENCE_EVALUATION_ENABLED=true
INTELLIGENCE_DEFAULT_TIMEFRAMES=M5,M15,H1,H4
INTELLIGENCE_MAX_TIMEFRAMES=8
INTELLIGENCE_MAX_LOOKBACK_CANDLES=300
INTELLIGENCE_MAX_EVENTS_PER_QUERY=200
INTELLIGENCE_EVENT_RETENTION_DAYS=30
INTELLIGENCE_DEDUPE_SECONDS=300
INTELLIGENCE_SWING_LEFT=3
INTELLIGENCE_SWING_RIGHT=3
INTELLIGENCE_BOS_METHOD=close
INTELLIGENCE_EQUAL_TOLERANCE_POINTS=10.0
INTELLIGENCE_FVG_MIN_POINTS=0.0
INTELLIGENCE_DISPLACEMENT_ATR_MULTIPLIER=1.5
INTELLIGENCE_SESSION_TIMEZONE=UTC
INTELLIGENCE_MAX_ZONES_PER_SYMBOL_TF=200
```

## Alert integration

Phase 23 alerts remain unchanged. Intelligence engine can best-effort forward emitted events to `alert_engine.on_feed_event(...)` when present. This does not create new alert rule types; it provides an additive observation hook for future rule expansion.

## Limitations / honesty

- **Not full ICT/SMC coverage**: current implementation is an initial deterministic subset (structure/FVG/displacement/regime/basic liquidity). Advanced MSS/CHoCH nuance, session range events, PDH/PDL/PWH/PWL lifecycle, MTF alignment, and confluence records are planned and partially scaffolded by schema/config but not fully implemented in this pass.
- **No broker order book**: liquidity events are inferred from price structure only.
- **Tolerance units**: `INTELLIGENCE_EQUAL_TOLERANCE_POINTS` is currently treated as price-unit tolerance for generic safety; symbol-point normalization should be tightened in a follow-up.
- **No live MT5 validation performed**. Tests use mocked MT5/temp SQLite.
- **No Phase 22 permissions**: uses existing shared API key auth model.

## Tests

- `tests/test_phase24_intelligence.py` — engine health/config/stats, candle evaluation persistence, event detail/filter, auth requirement, WS intelligence subscribe/unsubscribe.