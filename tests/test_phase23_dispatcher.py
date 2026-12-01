from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient


class _FakeTelegram:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []
        self.sent_count = 0
        self.failed_count = 0
        self.last_error = None

    async def send_message(self, text, chat_id=None):
        self.calls.append({"text": text, "chat_id": chat_id})
        if self.ok:
            self.sent_count += 1
            return {"ok": True, "status": "SENT", "target": "***1234", "response_meta": {"message_id": 1}}
        self.failed_count += 1
        self.last_error = "Telegram HTTP 500"
        return {"ok": False, "status": "FAILED", "target": "***1234", "error": "Telegram HTTP 500"}

    async def start(self):
        return None

    async def stop(self):
        return None

    def status(self):
        return {
            "enabled": True,
            "configured": True,
            "last_success_at": None,
            "last_failure_at": None,
            "last_error": self.last_error,
            "sent_count": self.sent_count,
            "failed_count": self.failed_count,
            "default_chat_configured": True,
        }


def _auth():
    return {"X-API-Key": "test-api-key"}


def test_dispatcher_persists_event_when_telegram_fails(app):
    with TestClient(app) as client:
        ctx = client.app.state.context
        ctx.alert_engine.telegram = _FakeTelegram(ok=False)
        ctx.alert_engine.dispatcher.telegram = ctx.alert_engine.telegram

        create = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={
                "name": "EUR fail",
                "symbol": "EURUSDm",
                "alert_type": "price_above",
                "condition": {"target_price": 1.0, "price_source": "mid"},
                "notification_channels": ["telegram"],
                "cooldown_seconds": 0,
            },
        )
        alert_id = create.json()["data"]["id"]

        async def run():
            await ctx.alert_engine.on_quotes([{"symbol": "EURUSDm", "status": "ok", "bid": 1.1, "ask": 1.1002, "mid": 1.1001}])

        asyncio.run(run())

        events = client.get("/api/v1/alerts/events", headers=_auth(), params={"alert_id": alert_id}).json()["data"]["events"]
        assert len(events) == 1
        history = client.get("/api/v1/notifications/history", headers=_auth()).json()["data"]["deliveries"]
        assert any(d["channel"] == "telegram" and d["status"] == "FAILED" for d in history)
        assert "bot" not in str(history).lower()


def test_dispatcher_internal_delivery(app):
    with TestClient(app) as client:
        ctx = client.app.state.context
        create = client.post(
            "/api/v1/alerts",
            headers=_auth(),
            json={
                "name": "EUR internal",
                "symbol": "EURUSDm",
                "alert_type": "price_above",
                "condition": {"target_price": 1.0, "price_source": "mid"},
                "notification_channels": ["internal"],
                "cooldown_seconds": 0,
            },
        )
        alert_id = create.json()["data"]["id"]

        async def run():
            await ctx.alert_engine.on_quotes([{"symbol": "EURUSDm", "status": "ok", "bid": 1.1, "ask": 1.1002, "mid": 1.1001}])

        asyncio.run(run())
        history = client.get("/api/v1/notifications/history", headers=_auth()).json()["data"]["deliveries"]
        assert any(d["channel"] == "internal" and d["status"] in {"SENT", "SKIPPED"} for d in history)
        events = client.get("/api/v1/alerts/events", headers=_auth(), params={"alert_id": alert_id}).json()["data"]["events"]
        assert len(events) == 1
