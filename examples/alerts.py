"""Example: Phase 23 market alerts via REST (read-only).

No real Telegram token required. Set API_BASE_URL/API_KEY in environment.
"""

from __future__ import annotations

import os

import httpx

BASE = os.getenv("API_BASE_URL", "http://127.0.0.1:8080")
API_KEY = os.getenv("API_KEY", "change-me")
HEADERS = {"X-API-Key": API_KEY}


def main() -> None:
    with httpx.Client(base_url=BASE, headers=HEADERS, timeout=10.0) as client:
        alert = {
            "name": "EURUSD mid above 1.1000",
            "symbol": "EURUSDm",
            "alert_type": "price_above",
            "condition": {"target_price": 1.1000, "price_source": "mid"},
            "notification_channels": ["internal", "telegram"],
            "cooldown_seconds": 60,
            "enabled": True,
        }
        r = client.post("/api/v1/alerts", json=alert)
        r.raise_for_status()
        created = r.json()["data"]
        print("created", created["id"], created["status"])

        r = client.get("/api/v1/alerts")
        r.raise_for_status()
        print("alerts", r.json()["data"]["count"])

        r = client.get("/api/v1/alerts/health")
        r.raise_for_status()
        print("health", r.json()["data"]["engine"]["running"])

        # Optional: test Telegram only when configured
        # t = client.post("/api/v1/notifications/test")
        # print(t.json())

        r = client.delete(f"/api/v1/alerts/{created['id']}")
        r.raise_for_status()
        print("deleted", r.json()["data"]["deleted"])


if __name__ == "__main__":
    main()
