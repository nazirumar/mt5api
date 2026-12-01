"""Telegram Bot API adapter. Secrets never logged or returned."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from ..core.logging import get_logger

logger = get_logger("nazbeen_mt5.alerts.telegram")


def _sanitize_error(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}"
    # Never include token-like fragments in error surfaces.
    if "bot" in text.lower() and "/" in text:
        return f"{type(exc).__name__}: Telegram request failed"
    return text[:300]


def _mask_target(chat_id: str | None) -> str | None:
    if not chat_id:
        return None
    text = str(chat_id)
    if len(text) <= 4:
        return "*" * len(text)
    return "*" * (len(text) - 4) + text[-4:]


class TelegramClient:
    def __init__(self, settings: Any):
        self.settings = settings
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._send_times: list[float] = []
        self.last_success_at: str | None = None
        self.last_failure_at: str | None = None
        self.last_error: str | None = None
        self.sent_count = 0
        self.failed_count = 0

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "TELEGRAM_ENABLED", False))

    @property
    def configured(self) -> bool:
        token = str(getattr(self.settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()
        chat = str(getattr(self.settings, "TELEGRAM_DEFAULT_CHAT_ID", "") or "").strip()
        return bool(token and chat)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error": self.last_error,
            "sent_count": self.sent_count,
            "failed_count": self.failed_count,
            "default_chat_configured": bool(str(getattr(self.settings, "TELEGRAM_DEFAULT_CHAT_ID", "") or "").strip()),
        }

    async def start(self) -> None:
        if self._client is None:
            timeout = float(getattr(self.settings, "TELEGRAM_TIMEOUT_SECONDS", 10.0))
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(timeout))

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _rate_limit(self) -> None:
        limit = int(getattr(self.settings, "TELEGRAM_RATE_LIMIT_PER_MINUTE", 20))
        limit = max(1, limit)
        while True:
            async with self._lock:
                now = time.monotonic()
                self._send_times = [t for t in self._send_times if now - t < 60.0]
                if len(self._send_times) < limit:
                    self._send_times.append(now)
                    return
                wait_for = 60.0 - (now - self._send_times[0]) + 0.01
            await asyncio.sleep(min(max(wait_for, 0.1), 5.0))

    async def send_message(self, text: str, *, chat_id: str | None = None) -> dict[str, Any]:
        if not self.enabled:
            self.failed_count += 1
            self.last_failure_at = _now_iso()
            self.last_error = "Telegram disabled"
            return {"ok": False, "status": "SKIPPED", "error": "Telegram disabled"}
        if not self.configured:
            self.failed_count += 1
            self.last_failure_at = _now_iso()
            self.last_error = "Telegram not configured"
            return {"ok": False, "status": "SKIPPED", "error": "Telegram not configured"}

        token = str(getattr(self.settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()
        target = str(chat_id or getattr(self.settings, "TELEGRAM_DEFAULT_CHAT_ID", "") or "").strip()
        if not target:
            self.failed_count += 1
            self.last_failure_at = _now_iso()
            self.last_error = "Telegram chat id missing"
            return {"ok": False, "status": "FAILED", "error": "Telegram chat id missing"}

        await self.start()
        assert self._client is not None
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": target,
            "text": str(text)[:4096],
            "disable_web_page_preview": True,
        }
        retries = int(getattr(self.settings, "TELEGRAM_MAX_RETRIES", 3))
        base = float(getattr(self.settings, "TELEGRAM_RETRY_BASE_SECONDS", 1.0))
        max_delay = float(getattr(self.settings, "TELEGRAM_RETRY_MAX_SECONDS", 30.0))

        last_error = "Telegram send failed"
        for attempt in range(retries + 1):
            try:
                await self._rate_limit()
                resp = await self._client.post(url, json=payload)
                if resp.status_code == 200:
                    body = resp.json() if resp.content else {}
                    if body.get("ok"):
                        self.sent_count += 1
                        self.last_success_at = _now_iso()
                        self.last_error = None
                        message_id = ((body.get("result") or {}) if isinstance(body, dict) else {}).get("message_id")
                        return {
                            "ok": True,
                            "status": "SENT",
                            "target": _mask_target(target),
                            "response_meta": {"message_id": message_id},
                        }
                    last_error = "Telegram API returned ok=false"
                elif resp.status_code == 429:
                    retry_after = 1.0
                    try:
                        retry_after = float((resp.json() or {}).get("parameters", {}).get("retry_after", 1.0))
                    except Exception:
                        retry_after = 1.0
                    last_error = "Telegram rate limited"
                    if attempt < retries:
                        await asyncio.sleep(min(max(retry_after, base), max_delay))
                        continue
                else:
                    last_error = f"Telegram HTTP {resp.status_code}"
            except Exception as exc:
                last_error = _sanitize_error(exc)
            if attempt < retries:
                delay = min(max_delay, base * (2 ** attempt))
                await asyncio.sleep(delay)

        self.failed_count += 1
        self.last_failure_at = _now_iso()
        self.last_error = last_error
        logger.warning("Telegram delivery failed: %s", last_error)
        return {"ok": False, "status": "FAILED", "target": _mask_target(target), "error": last_error}

    async def test_connection(self) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "configured": self.configured, "enabled": False, "error": "Telegram disabled"}
        if not self.configured:
            return {"ok": False, "configured": False, "enabled": True, "error": "Telegram not configured"}
        await self.start()
        assert self._client is not None
        token = str(getattr(self.settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()
        url = f"https://api.telegram.org/bot{token}/getMe"
        try:
            resp = await self._client.get(url)
            body = resp.json() if resp.content else {}
            ok = resp.status_code == 200 and bool(body.get("ok"))
            return {
                "ok": ok,
                "configured": True,
                "enabled": True,
                "bot": ((body.get("result") or {}).get("username") if isinstance(body, dict) else None),
                "error": None if ok else f"Telegram HTTP {resp.status_code}",
            }
        except Exception as exc:
            err = _sanitize_error(exc)
            return {"ok": False, "configured": True, "enabled": True, "error": err}


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def format_alert_message(event: dict[str, Any]) -> str:
    payload = dict(event.get("payload") or {})
    alert_name = str(payload.get("alert_name") or event.get("event_type") or "Alert")
    symbol = str(event.get("symbol") or payload.get("symbol") or "-")
    timeframe = str(event.get("timeframe") or payload.get("timeframe") or "-")
    severity = str(event.get("severity") or "INFO")
    triggered_at = str(event.get("triggered_at") or payload.get("triggered_at") or "-")
    reason = str(payload.get("reason") or payload.get("message") or event.get("event_type") or "Alert triggered")
    observed = payload.get("observed")
    target = payload.get("target")
    lines = [
        f"Alert: {alert_name}",
        f"Symbol: {symbol}",
        f"Timeframe: {timeframe}",
        f"Severity: {severity}",
        f"Time: {triggered_at}",
        f"Reason: {reason}",
    ]
    if observed is not None:
        lines.append(f"Observed: {observed}")
    if target is not None:
        lines.append(f"Target: {target}")
    lines.append("Source: Nazbeen MT5 Market Data API")
    # Plain text; Telegram will receive it as plain message body.
    return "\n".join(str(line)[:500] for line in lines)
