"""Example: subscribe to Phase 23 alert/notification WebSocket events.

Requires an authenticated WebSocket connection. No trading actions.
"""

from __future__ import annotations

import asyncio
import json
import os

import websockets

WS_URL = os.getenv("WS_URL", "ws://127.0.0.1:8080/ws/market")
API_KEY = os.getenv("API_KEY", "change-me")


async def main() -> None:
    async with websockets.connect(WS_URL) as ws:
        await ws.send(json.dumps({"action": "auth", "api_key": API_KEY}))
        print(await ws.recv())

        await ws.send(json.dumps({"action": "subscribe_alerts"}))
        print(await ws.recv())

        print("Listening for alert.triggered / notification.* events...")
        for _ in range(10):
            msg = await asyncio.wait_for(ws.recv(), timeout=30)
            print(msg)


if __name__ == "__main__":
    asyncio.run(main())
