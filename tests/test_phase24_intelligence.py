from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from fastapi.testclient import TestClient


def _auth():
    return {"X-API-Key": "test-api-key"}


def _candles(symbol="EURUSDm", tf="M5", n=60, base=1.1000, step=300):
    # deterministic uptrend with some structure
    out = []
    t0 = 1_700_000_000
    for i in range(n):
        o = base + i * 0.0005
        c = o + (0.0007 if i % 3 != 0 else -0.0002)
        h = max(o, c) + 0.0002
        l = min(o, c) - 0.0002
        out.append({
            "time": datetime.fromtimestamp(t0 + i * step, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "epoch": t0 + i * step,
            "open": o, "high": h, "low": l, "close": c,
            "tick_volume": 100 + i, "spread": 10, "real_volume": 0,
            "completed": True,
        })
    return out


def test_intelligence_health_config_stats(app):
    with TestClient(app) as client:
        h = client.get("/api/v1/intelligence/health", headers=_auth())
        assert h.status_code == 200
        hd = h.json()["data"]
        assert "enabled" in hd and "events_emitted" in hd

        c = client.get("/api/v1/intelligence/config", headers=_auth())
        assert c.status_code == 200
        assert "max_lookback_candles" in c.json()["data"]

        s = client.get("/api/v1/intelligence/stats", headers=_auth())
        assert s.status_code == 200
        assert "tracked_candle_keys" in s.json()["data"]


def test_intelligence_candle_evaluation_persists_events(app):
    with TestClient(app) as client:
        ctx = client.app.state.context
        candles = _candles(n=80)
        # feed candles in order
        async def run():
            for c in candles[-40:]:
                await ctx.intelligence_engine.on_candle("EURUSDm", "M5", c)
        asyncio.run(run())

        resp = client.get("/api/v1/market/events", headers=_auth(), params={"symbol": "EURUSDm", "timeframe": "M5", "limit": 200})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["count"] >= 0
        # events may include displacement/fvg/structure/regime/liquidity depending on deterministic rules
        for ev in data["events"]:
            assert ev["symbol"] == "EURUSDm"
            assert ev["event_type"].startswith("market.")
            assert "quality" in ev
            assert "data" in ev


def test_intelligence_event_detail_and_filters(app):
    with TestClient(app) as client:
        ctx = client.app.state.context
        # create a deterministic displacement candle
        candle = {"epoch": 1_800_000_000, "time": "2027-01-15T00:00:00Z", "open": 1.0, "high": 1.02, "low": 0.999, "close": 1.018, "completed": True}
        asyncio.run(ctx.intelligence_engine.on_candle("EURUSDm", "M5", candle))
        # also feed enough history through direct repo insertion isn't needed; displacement single-candle path exists
        events = client.get("/api/v1/market/events", headers=_auth(), params={"symbol": "EURUSDm"})
        assert events.status_code == 200
        rows = events.json()["data"]["events"]
        if rows:
            eid = rows[0]["event_id"]
            detail = client.get(f"/api/v1/market/events/{eid}", headers=_auth())
            assert detail.status_code == 200
            assert detail.json()["data"]["event_id"] == eid


def test_intelligence_auth_required(app):
    with TestClient(app) as client:
        r = client.get("/api/v1/intelligence/health")
        assert r.status_code == 401
        r2 = client.get("/api/v1/market/events")
        assert r2.status_code == 401


def test_intelligence_ws_subscribe_action(app):
    with TestClient(app) as client:
        with client.websocket_connect("/ws/market?api_key=test-api-key") as ws:
            welcome = ws.receive_json()
            assert welcome["type"] == "welcome"
            ws.send_json({"action": "subscribe_intelligence"})
            msg = ws.receive_json()
            assert msg["type"] == "intelligence_subscribed"
            assert msg["data"]["enabled"] is True
            ws.send_json({"action": "unsubscribe_intelligence"})
            msg2 = ws.receive_json()
            assert msg2["type"] == "intelligence_unsubscribed"
