"""Notification dispatch queue and delivery workers."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from ..core.logging import get_logger
from .telegram import TelegramClient, format_alert_message

logger = get_logger("nazbeen_mt5.alerts.dispatcher")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class NotificationDispatcher:
    def __init__(self, settings: Any, repository: Any, telegram: TelegramClient, subscriptions: Any = None):
        self.settings = settings
        self.repository = repository
        self.telegram = telegram
        self.subscriptions = subscriptions
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._workers: list[asyncio.Task] = []
        self._running = False
        self._enqueued = 0
        self._processed = 0

    @property
    def running(self) -> bool:
        return self._running

    def stats(self) -> dict[str, Any]:
        qsize = self._queue.qsize() if self._queue else 0
        cap = self._queue.maxsize if self._queue else 0
        return {
            "running": self._running,
            "queue_size": qsize,
            "queue_capacity": cap,
            "enqueued": self._enqueued,
            "processed": self._processed,
            "telegram": self.telegram.status(),
        }

    async def start(self) -> None:
        if self._running:
            return
        self._queue = asyncio.Queue(maxsize=int(getattr(self.settings, "ALERTS_DISPATCH_QUEUE_MAX", 500)))
        self._running = True
        await self.telegram.start()
        self._workers = [asyncio.create_task(self._worker(i), name=f"alert-dispatch-{i}") for i in range(1)]

    async def stop(self) -> None:
        self._running = False
        if self._queue is not None:
            for _ in self._workers:
                try:
                    self._queue.put_nowait({"_stop": True})
                except asyncio.QueueFull:
                    pass
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._queue = None
        await self.telegram.stop()

    async def enqueue_event(self, event: dict[str, Any], channels: list[str]) -> list[dict[str, Any]]:
        deliveries: list[dict[str, Any]] = []
        for channel in channels:
            delivery = await asyncio.to_thread(
                self.repository.create_delivery,
                {
                    "event_id": event["id"],
                    "channel": channel,
                    "status": "PENDING",
                    "target": None,
                },
            )
            deliveries.append(delivery)
            await self._enqueue({"delivery_id": delivery["id"], "event": event, "channel": channel})
        return deliveries

    async def _enqueue(self, item: dict[str, Any]) -> None:
        if self._queue is None:
            # In DISABLE_BACKGROUND/test mode, process synchronously if possible.
            await self._handle(item)
            return
        try:
            self._queue.put_nowait(item)
            self._enqueued += 1
        except asyncio.QueueFull:
            logger.warning("Alert dispatch queue full; dropping delivery item")
            delivery_id = item.get("delivery_id")
            if delivery_id:
                await asyncio.to_thread(
                    self.repository.update_delivery,
                    delivery_id,
                    {"status": "FAILED", "error": "Dispatch queue full", "last_attempt_at": _now()},
                )

    async def _worker(self, _idx: int) -> None:
        assert self._queue is not None
        while True:
            item = await self._queue.get()
            try:
                if item.get("_stop"):
                    return
                await self._handle(item)
            except Exception as exc:  # pragma: no cover
                logger.warning("Dispatch worker error: %s", type(exc).__name__)
            finally:
                self._queue.task_done()

    async def _handle(self, item: dict[str, Any]) -> None:
        delivery_id = str(item.get("delivery_id") or "")
        event = dict(item.get("event") or {})
        channel = str(item.get("channel") or "")
        if not delivery_id or not event or not channel:
            return
        if channel == "telegram":
            result = await self.telegram.send_message(format_alert_message(event))
        elif channel == "internal":
            result = await self._deliver_internal(event)
        else:
            result = {"ok": False, "status": "SKIPPED", "error": f"Unsupported channel: {channel}"}

        attempts = int((await asyncio.to_thread(self._get_delivery_attempts, delivery_id)) or 0) + 1
        update = {
            "status": result.get("status") or ("SENT" if result.get("ok") else "FAILED"),
            "attempts": attempts,
            "last_attempt_at": _now(),
            "target": result.get("target"),
            "error": result.get("error"),
            "response_meta": result.get("response_meta"),
        }
        if result.get("ok"):
            update["delivered_at"] = _now()
        await asyncio.to_thread(self.repository.update_delivery, delivery_id, update)
        await self._refresh_event_status(event.get("id"))
        await self._publish_delivery_event(event, channel, update)
        self._processed += 1

    def _get_delivery_attempts(self, delivery_id: str) -> int:
        try:
            with self.repository.session_factory() as session:
                from ..database.models import NotificationDelivery

                row = session.get(NotificationDelivery, str(delivery_id))
                return int(row.attempts or 0) if row else 0
        except Exception:
            return 0

    async def _refresh_event_status(self, event_id: Any) -> None:
        if not event_id:
            return
        try:
            with self.repository.session_factory() as session:
                from ..database.models import AlertEvent, NotificationDelivery

                rows = list(
                    session.scalars(
                        __import__("sqlalchemy").select(NotificationDelivery).where(NotificationDelivery.event_id == str(event_id))
                    ).all()
                )
                event = session.get(AlertEvent, str(event_id))
                if event is None:
                    return
                statuses = {str(r.status).upper() for r in rows}
                if not statuses:
                    event.delivery_status = "PENDING"
                elif statuses <= {"SENT", "SKIPPED"}:
                    event.delivery_status = "DELIVERED"
                elif "SENT" in statuses and ("FAILED" in statuses or "PENDING" in statuses or "RETRYING" in statuses):
                    event.delivery_status = "PARTIAL"
                elif statuses <= {"FAILED"}:
                    event.delivery_status = "FAILED"
                elif statuses <= {"SKIPPED"}:
                    event.delivery_status = "SKIPPED"
                else:
                    event.delivery_status = "PENDING"
                session.commit()
        except Exception:
            pass

    async def _deliver_internal(self, event: dict[str, Any]) -> dict[str, Any]:
        if self.subscriptions is None:
            return {"ok": True, "status": "SKIPPED", "target": "internal"}
        try:
            payload = {
                "type": "notification.sent",
                "data": {
                    "event_id": event.get("id"),
                    "alert_id": event.get("alert_id"),
                    "channel": "internal",
                    "event_type": event.get("event_type"),
                    "symbol": event.get("symbol"),
                    "timeframe": event.get("timeframe"),
                    "severity": event.get("severity"),
                    "triggered_at": event.get("triggered_at"),
                },
            }
            publisher = getattr(self.subscriptions, "publish_alert_event", None) or getattr(self.subscriptions, "publish_all", None)
            if publisher:
                publisher(payload)
            return {"ok": True, "status": "SENT", "target": "internal"}
        except Exception as exc:
            return {"ok": False, "status": "FAILED", "target": "internal", "error": type(exc).__name__}

    async def _publish_delivery_event(self, event: dict[str, Any], channel: str, update: dict[str, Any]) -> None:
        if self.subscriptions is None:
            return
        status = str(update.get("status") or "").upper()
        event_type = "notification.sent" if status == "SENT" else "notification.failed" if status in {"FAILED"} else None
        if not event_type:
            return
        try:
            publisher = getattr(self.subscriptions, "publish_alert_event", None) or getattr(self.subscriptions, "publish_all", None)
            if not publisher:
                return
            publisher(
                {
                    "type": event_type,
                    "data": {
                        "event_id": event.get("id"),
                        "alert_id": event.get("alert_id"),
                        "channel": channel,
                        "status": status,
                        "error": update.get("error"),
                        "timestamp": _now().isoformat().replace("+00:00", "Z"),
                    },
                }
            )
        except Exception:
            pass
