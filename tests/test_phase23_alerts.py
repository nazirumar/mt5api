from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient


def _auth():
    return {"X-API-Key": "test-api-key"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_alert_crud_lifecycle(app):
    with TestClient(app) as client:
        create = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={
                "name": "EURUSD above",
                "symbol": "EURUSDm",
                "alert_type": "price_above",
                "condition": {"target_price": 1.1, "price_source": "mid"},
                "notification_channels": ["internal"],
                "cooldown_seconds": 0,
            },
        )
        assert create.status_code == 200
        body = create.json()["data"]
        alert_id = body["id"]
        assert body["status"] == "ACTIVE"
        assert body["symbol"] == "EURUSDm"

        listed = client.get("/api/v1/alerts", headers=_auth())
        assert listed.status_code == 200
        assert any(a["id"] == alert_id for a in listed.json()["data"]["alerts"])

        patched = client.patch(
            f"/api/v1/alerts/{alert_id}",
            headers=_auth(),
            json={"name": "EURUSD above updated", "cooldown_seconds": 5},
        )
        assert patched.status_code == 200
        assert patched.json()["data"]["name"] == "EURUSD above updated"

        disabled = client.post(f"/api/v1/alerts/{alert_id}/disable", headers=_auth())
        assert disabled.status_code == 200
        assert disabled.json()["data"]["status"] == "PAUSED"

        enabled = client.post(f"/api/v1/alerts/{alert_id}/enable", headers=_auth())
        assert enabled.status_code == 200
        assert enabled.json()["data"]["status"] == "ACTIVE"

        deleted = client.delete(f"/api/v1/alerts/{alert_id}", headers=_auth())
        assert deleted.status_code == 200
        assert deleted.json()["data"]["deleted"] is True


def test_alert_validation_and_symbol_check(app):
    with TestClient(app) as client:
        bad_symbol = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={"name": "Bad", "symbol": "NOPE", "alert_type": "price_above", "condition": {"target_price": 1}},
        )
        assert bad_symbol.status_code == 404

        missing_target = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={"name": "Bad", "symbol": "EURUSDm", "alert_type": "price_above", "condition": {}},
        )
        assert missing_target.status_code == 422

        bad_tf = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={
                "name": "Candle",
                "symbol": "EURUSDm",
                "alert_type": "candle_close",
                "condition": {},
            },
        )
        assert bad_tf.status_code == 422


def test_price_alert_trigger_dedupe_and_persisted_event(app):
    with TestClient(app) as client:
        ctx = client.app.state.context
        create = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={
                "name": "Cross 1.085",
                "symbol": "EURUSDm",
                "alert_type": "price_crossing",
                "condition": {"target_price": 1.0850, "price_source": "mid"},
                "notification_channels": ["internal"],
            },
        )
        alert_id = create.json()["data"]["id"]

        async def run():
            await ctx.alert_engine.on_quotes([{"symbol": "EURUSDm", "status": "ok", "bid": 1.0840, "ask": 1.0842, "mid": 1.0841, "timestamp": _iso(datetime.now(timezone.utc))}])
            await ctx.alert_engine.on_quotes([{"symbol": "EURUSDm", "status": "ok", "bid": 1.0855, "ask": 1.0857, "mid": 1.0856, "timestamp": _iso(datetime.now(timezone.utc))}])
            await ctx.alert_engine.on_quotes([{"symbol": "EURUSDm", "status": "ok", "bid": 1.0856, "ask": 1.0858, "mid": 1.0857, "timestamp": _iso(datetime.now(timezone.utc))}])

        asyncio.run(run())

        events = client.get("/api/v1/alerts/events", headers=_auth(), params={"alert_id": alert_id})
        assert events.status_code == 200
        rows = events.json()["data"]["events"]
        assert len(rows) == 1
        assert rows[0]["event_type"] == "alert.triggered"


def test_candle_alert_only_on_completed_candle(app):
    with TestClient(app) as client:
        ctx = client.app.state.context
        create = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={
                "name": "M1 close",
                "symbol": "EURUSDm",
                "alert_type": "candle_close",
                "timeframe": "M1",
                "condition": {},
                "notification_channels": ["internal"],
            },
        )
        alert_id = create.json()["data"]["id"]

        async def run():
            await ctx.alert_engine.on_candle("EURUSDm", "M1", {"epoch": 1000, "time": _iso(datetime.now(timezone.utc)), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "completed": False})
            await ctx.alert_engine.on_candle("EURUSDm", "M1", {"epoch": 1000, "time": _iso(datetime.now(timezone.utc)), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "completed": True})
            await ctx.alert_engine.on_candle("EURUSDm", "M1", {"epoch": 1000, "time": _iso(datetime.now(timezone.utc)), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "completed": True})

        asyncio.run(run())

        events = client.get("/api/v1/alerts/events", headers=_auth(), params={"alert_id": alert_id}).json()["data"]["events"]
        assert len(events) == 1


def test_telegram_test_endpoint_uses_mock(monkeypatch, app):
    with TestClient(app) as client:
        ctx = client.app.state.context

        async def fake_send(text, chat_id=None):
            return {"ok": True, "status": "SENT", "target": "***1234", "response_meta": {"message_id": 1}}

        monkeypatch.setattr(ctx.alert_engine.telegram, "send_message", fake_send)
        resp = client.post("/api/v1/notifications/test", headers=_auth())
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["sent"] is True
        assert data["target"] == "***1234"
        assert "bot" not in str(data).lower() or "token" not in str(data).lower()


def test_alert_health_endpoint(app):
    with TestClient(app) as client:
        resp = client.get("/api/v1/alerts/health", headers=_auth())
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert "engine" in data
        assert "alerts" in data
        assert "telegram" in data
        assert "token" not in str(data).lower()
