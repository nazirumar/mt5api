"""Cache-first historical retrieval, gap detection, and bounded repair."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Callable, Mapping, Sequence

from ..core.exceptions import InvalidRequestError
from ..database.migrations import HISTORY_SCHEMA_VERSION
from ..database.repositories import record_event
from ..mt5.candles import parse_datetime
from ..mt5.timeframes import TIMEFRAME_SECONDS, normalize_timeframe
from ..reliability.candles import detect_candle_gaps
from ..reliability.common import settings_to_params
from . import repository
from .common import (
    coverage_status,
    deduplicate_candles,
    expected_interval_count,
    iso_range,
    validate_candle_records,
)

_CANDLE_OUTPUT_FIELDS = (
    "time",
    "epoch",
    "open",
    "high",
    "low",
    "close",
    "tick_volume",
    "real_volume",
    "spread",
    "completed",
)


def _safe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:300]}"


def _public_candle(item: Mapping[str, Any]) -> dict[str, Any]:
    return {field: item.get(field) for field in _CANDLE_OUTPUT_FIELDS}


class HistoricalDataService:
    """Historical cache orchestrator.

    All MT5 access goes through the injected ``CandleService``; all persistence
    goes through the small repository helpers. The service never fabricates data.
    """

    def __init__(
        self,
        settings: Any,
        candle_service: Any,
        session_factory: Any,
        *,
        symbol_service: Any = None,
    ) -> None:
        self.settings = settings
        self.candles = candle_service
        self.symbols = symbol_service
        self.session_factory = session_factory
        self._params = settings_to_params(settings)
        self._inflight: dict[tuple[Any, ...], tuple[threading.Event, dict[str, Any]]] = {}
        self._inflight_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._request_counts: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._stats: dict[str, int] = {
            "cache_hits": 0,
            "cache_misses": 0,
            "mt5_fetches": 0,
            "mt5_failures": 0,
            "candles_stored": 0,
            "candles_rejected": 0,
            "repairs_completed": 0,
            "repairs_failed": 0,
        }
        self._queue: asyncio.Queue | None = None
        self._workers: list[asyncio.Task] = []
        self._running = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._running or self.settings.DISABLE_BACKGROUND:
            return
        if not self.settings.HISTORY_CACHE_ENABLED:
            return
        self._queue = asyncio.Queue(maxsize=int(self.settings.HISTORY_REPAIR_QUEUE_MAX))
        self._running = True
        for _ in range(int(self.settings.HISTORY_REPAIR_MAX_CONCURRENT)):
            self._workers.append(asyncio.create_task(self._worker(), name="history-repair"))

    async def stop(self) -> None:
        self._running = False
        if self._queue is not None:
            for _ in self._workers:
                try:
                    self._queue.put_nowait((0, None))
                except asyncio.QueueFull:
                    break
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._queue = None

    async def _worker(self) -> None:
        assert self._queue is not None
        while True:
            _, job_id = await self._queue.get()
            try:
                if job_id is None:
                    return
                await asyncio.to_thread(self.process_job, str(job_id))
            except Exception as exc:  # pragma: no cover - worker must survive
                with self._stats_lock:
                    self._stats["repairs_failed"] += 1
                record_event(
                    self.session_factory,
                    "history_repair",
                    f"Repair worker error: {type(exc).__name__}",
                    level="ERROR",
                )
            finally:
                self._queue.task_done()

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------
    def _bounds(
        self,
        symbol: str,
        timeframe: str,
        limit: int | None,
        start: str | None,
        end: str | None,
    ) -> tuple[str, int, int | None, int | None, str | None, str | None]:
        tf = normalize_timeframe(timeframe)
        count = min(
            int(limit if limit is not None else self.settings.DEFAULT_CANDLE_LIMIT),
            int(self.settings.MAX_CANDLE_LIMIT),
        )
        if count <= 0:
            raise InvalidRequestError("limit must be greater than zero")
        start_epoch = int(parse_datetime(start, "start").timestamp()) if start else None
        end_epoch = int(parse_datetime(end, "end").timestamp()) if end else None
        if start_epoch is not None and end_epoch is not None:
            if end_epoch <= start_epoch:
                raise InvalidRequestError("end must be later than start")
            max_seconds = int(self.settings.MAX_CANDLE_RANGE_DAYS) * 86400
            if end_epoch - start_epoch > max_seconds:
                raise InvalidRequestError(
                    f"Candle range exceeds MAX_CANDLE_RANGE_DAYS ({self.settings.MAX_CANDLE_RANGE_DAYS})"
                )
        return tf, count, start_epoch, end_epoch, start, end

    @staticmethod
    def _cache_hit_recent(cached: Sequence[Mapping[str, Any]], count: int, now: float, duration: int, freshness: int) -> bool:
        if not cached or len(cached) < count:
            return False
        latest = int(cached[-1].get("epoch") or 0)
        return latest > 0 and latest <= now + freshness and now - latest <= freshness + duration

    def _cache_hit_range(
        self, cached: Sequence[Mapping[str, Any]], start_epoch: int, end_epoch: int, tf: str
    ) -> tuple[bool, dict[str, Any]]:
        expected = min(
            expected_interval_count(start_epoch, end_epoch, tf),
            int(self.settings.HISTORY_FETCH_MAX_CANDLES),
        )
        detection = detect_candle_gaps(cached, tf, self._params, time.time())
        suspicious = int(detection.get("suspicious_gap_count") or 0)
        return len(cached) >= expected and suspicious == 0, detection

    def retrieve(
        self,
        symbol: str,
        timeframe: str,
        limit: int | None = None,
        start: str | None = None,
        end: str | None = None,
        *,
        info: Any = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Return compatibility result plus Phase 21 retrieval metadata."""
        tf, count, start_epoch, end_epoch, original_start, original_end = self._bounds(
            symbol, timeframe, limit, start, end
        )
        duration = int(TIMEFRAME_SECONDS[tf])
        now = time.time()
        fetch_limit = min(count, int(self.settings.HISTORY_FETCH_MAX_CANDLES))
        key = (symbol, tf, fetch_limit, start_epoch, end_epoch)
        metadata: dict[str, Any] = {
            "cache_enabled": bool(self.settings.HISTORY_CACHE_ENABLED and use_cache),
            "data_source": "MT5",
            "cache_hit": False,
            "cache_hit_ratio": 0.0,
            "fetch_occurred": False,
            "fetch_duration_seconds": 0.0,
            "fetch_error": None,
            "cache_updated_at": None,
            "gap_status": "UNKNOWN",
            "rejection_reasons": [],
            "warnings": [],
            "schema_version": HISTORY_SCHEMA_VERSION,
            "coverage": None,
            "stored": {"inserted": 0, "updated": 0, "unchanged": 0, "corrections": 0},
            "duplicate_candles": 0,
            "candles_reordered": False,
        }
        cached: list[dict[str, Any]] = []
        if metadata["cache_enabled"]:
            cached = repository.get_candles(
                self.session_factory,
                symbol,
                tf,
                start_epoch=start_epoch,
                end_epoch=end_epoch,
                limit=fetch_limit,
            )
            if cached:
                metadata["cache_updated_at"] = cached[-1].get("verified_at")

        hit = False
        detection: dict[str, Any] = {"suspicious_gap_count": 0}
        if metadata["cache_enabled"] and cached:
            if start_epoch is None:
                hit = self._cache_hit_recent(
                    cached,
                    count,
                    now,
                    duration,
                    int(self.settings.HISTORY_CACHE_FRESHNESS_SECONDS),
                )
            else:
                hit, detection = self._cache_hit_range(cached, start_epoch, end_epoch, tf)

        if hit:
            with self._stats_lock:
                self._stats["cache_hits"] += 1
            metadata.update(
                {
                    "data_source": "CACHE",
                    "cache_hit": True,
                    "cache_hit_ratio": 1.0,
                    "gap_status": "NO_SUSPICIOUS_GAPS"
                    if int(detection.get("suspicious_gap_count") or 0) == 0
                    else "GAPS_DETECTED",
                    "coverage": {
                        "cached_candles": len(cached),
                        "expected_candles": (
                            expected_interval_count(start_epoch, end_epoch, tf)
                            if start_epoch is not None and end_epoch is not None
                            else None
                        ),
                        "scope": "cached range only; not the instrument's full history",
                    },
                }
            )
            candles = [_public_candle(item) for item in cached[-count:]]
            return self._response(symbol, tf, count, candles, metadata)

        with self._stats_lock:
            self._stats["cache_misses"] += 1

        def fetch() -> dict[str, Any]:
            if start_epoch is not None or end_epoch is not None:
                return self.candles.get_candles(
                    symbol,
                    tf,
                    limit=fetch_limit,
                    start=original_start,
                    end=original_end,
                    info=info,
                )
            return self.candles.get_candles(symbol, tf, limit=fetch_limit, info=info)

        started = time.monotonic()
        metadata["fetch_occurred"] = True
        try:
            fetched = self._fetch_with_dedupe(key, fetch)
        except Exception as exc:
            metadata["fetch_error"] = _safe_error(exc)
            metadata["warnings"].append("MT5 history fetch failed; returned cached data only")
            with self._stats_lock:
                self._stats["mt5_failures"] += 1
            if not cached:
                raise
            candles = [_public_candle(item) for item in cached[-count:]]
            metadata["data_source"] = "CACHE"
            metadata["cache_hit_ratio"] = 0.0
            metadata["coverage"] = {
                "cached_candles": len(cached),
                "expected_candles": (
                    expected_interval_count(start_epoch, end_epoch, tf)
                    if start_epoch is not None and end_epoch is not None
                    else None
                ),
                "scope": "cached range only; not the instrument's full history",
            }
            return self._response(symbol, tf, count, candles, metadata)
        finally:
            metadata["fetch_duration_seconds"] = round(time.monotonic() - started, 4)

        with self._stats_lock:
            self._stats["mt5_fetches"] += 1
        raw = list(fetched.get("candles") or [])
        checked = validate_candle_records(
            raw,
            tf,
            now_epoch=now,
            future_tolerance_seconds=float(self.settings.DQ_FUTURE_TOLERANCE_SECONDS),
        )
        metadata["rejection_reasons"] = checked["rejected"]
        metadata["duplicate_candles"] = int(checked["duplicate_count"])
        metadata["candles_reordered"] = bool(checked["reordered"])
        metadata["cache_hit_ratio"] = round(min(1.0, len(cached) / max(1, count)), 4)
        metadata["data_source"] = "MIXED" if cached else "MT5"
        if checked["rejected"]:
            metadata["warnings"].append(
                f"Rejected {checked['invalid_count']} invalid candle record(s)"
            )

        stored = {"inserted": 0, "updated": 0, "unchanged": 0, "corrections": 0}
        if checked["valid"] and metadata["cache_enabled"]:
            stored = repository.upsert_candles(
                self.session_factory,
                symbol,
                tf,
                checked["valid"],
                source="mt5",
            )
            with self._stats_lock:
                self._stats["candles_stored"] += int(stored["inserted"]) + int(stored["updated"])
                self._stats["candles_rejected"] += int(checked["invalid_count"])

        final_cached = repository.get_candles(
            self.session_factory,
            symbol,
            tf,
            start_epoch=start_epoch,
            end_epoch=end_epoch,
            limit=fetch_limit,
        )
        if final_cached:
            metadata["cache_updated_at"] = final_cached[-1].get("verified_at")
            if start_epoch is not None:
                _, detection = self._cache_hit_range(final_cached, start_epoch, end_epoch, tf)
            else:
                detection = detect_candle_gaps(final_cached, tf, self._params, time.time())
        metadata["gap_status"] = (
            "GAPS_DETECTED"
            if int(detection.get("suspicious_gap_count") or 0) > 0
            else "NO_SUSPICIOUS_GAPS"
        )
        metadata["coverage"] = {
            "cached_candles": len(final_cached),
            "expected_candles": (
                expected_interval_count(start_epoch, end_epoch, tf)
                if start_epoch is not None and end_epoch is not None
                else None
            ),
            "scope": "cached range only; not the instrument's full history",
        }
        metadata["stored"] = stored
        candles = [_public_candle(item) for item in final_cached[-count:]] or [
            _public_candle(item) for item in checked["valid"][-count:]
        ]
        return self._response(symbol, tf, count, candles, metadata)

    @staticmethod
    def _response(
        symbol: str,
        timeframe: str,
        count: int,
        candles: list[dict[str, Any]],
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "result": {
                "symbol": symbol,
                "timeframe": timeframe,
                "count": len(candles),
                "limit": count,
                "candles": candles,
                "source": "mt5_history",
            },
            "metadata": metadata,
        }

    def _fetch_with_dedupe(
        self, key: tuple[Any, ...], fetcher: Callable[[], dict[str, Any]]
    ) -> dict[str, Any] | None:
        with self._inflight_lock:
            entry = self._inflight.get(key)
            owner = entry is None
            if owner:
                event: threading.Event = threading.Event()
                box: dict[str, Any] = {}
                entry = (event, box)
                self._inflight[key] = entry
            else:
                event, box = entry  # type: ignore[misc]
        if not owner:
            event.wait(timeout=float(self.settings.HISTORY_FETCH_WAIT_SECONDS))
            return box.get("result")
        try:
            result = fetcher()
            box["result"] = result
            return result
        except BaseException as exc:
            box["error"] = _safe_error(exc)
            raise
        finally:
            with self._inflight_lock:
                self._inflight.pop(key, None)
            event.set()

    # ------------------------------------------------------------------
    # Stream ingestion and coverage
    # ------------------------------------------------------------------
    def store_stream_candle(
        self, symbol: str, timeframe: str, candle: Mapping[str, Any]
    ) -> dict[str, Any]:
        checked = validate_candle_records(
            [candle],
            timeframe,
            future_tolerance_seconds=float(self.settings.DQ_FUTURE_TOLERANCE_SECONDS),
        )
        if not checked["valid"]:
            return {"inserted": 0, "updated": 0, "rejected": checked["invalid_count"]}
        result = repository.upsert_candles(
            self.session_factory,
            symbol,
            checked["timeframe"],
            checked["valid"],
            source="stream",
        )
        with self._stats_lock:
            self._stats["candles_stored"] += int(result["inserted"]) + int(result["updated"])
        return result

    def detect_gaps(
        self, symbol: str, timeframe: str, *, limit: int | None = None
    ) -> dict[str, Any]:
        tf = normalize_timeframe(timeframe)
        scan = min(int(limit or self.settings.HISTORY_GAP_SCAN_LIMIT), int(self.settings.HISTORY_GAP_SCAN_LIMIT))
        cached = repository.get_candles(self.session_factory, symbol, tf, limit=scan)
        result = detect_candle_gaps(cached, tf, self._params, time.time())
        persisted: list[dict[str, Any]] = []
        for gap in result.get("gaps", []):
            suspicious = not bool(gap.get("likely_expected"))
            entry = {
                "symbol": symbol,
                "timeframe": tf,
                "gap_start": int(gap["gap_start_epoch"]),
                "gap_end": int(gap["gap_end_epoch"]),
                "expected_count": int(gap.get("expected_candle_count") or 0),
                "missing_count": int(gap.get("missing_interval_count") or 0),
                "severity": str(gap.get("severity") or "UNKNOWN"),
                "classification": "SUSPICIOUS" if suspicious else "EXPECTED",
                "status": "PENDING" if suspicious else "SKIPPED",
                "details": {
                    "reason": gap.get("reason"),
                    "detected_at": gap.get("detected_at"),
                },
            }
            persisted.append(repository.upsert_gap(self.session_factory, entry, preserve_status=True))
        return {
            "symbol": symbol,
            "timeframe": tf,
            "scanned_candles": len(cached),
            "gap_count": result.get("gap_count", 0),
            "suspicious_gap_count": result.get("suspicious_gap_count", 0),
            "maximum_severity": result.get("maximum_severity", "INFO"),
            "gaps": persisted,
        }

    def coverage(self, symbol: str | None = None, timeframe: str | None = None) -> list[dict[str, Any]]:
        rows = repository.coverage(self.session_factory, symbol=symbol, timeframe=timeframe)
        output: list[dict[str, Any]] = []
        for row in rows:
            tf = normalize_timeframe(row["timeframe"])
            expected = expected_interval_count(
                int(row["earliest_cached_epoch"]), int(row["latest_cached_epoch"]), tf
            )
            gaps = self.detect_gaps(row["symbol"], tf)
            suspicious = int(gaps["suspicious_gap_count"])
            output.append(
                {
                    **row,
                    "coverage_status": coverage_status(
                        cached_count=int(row["cached_candles"]),
                        expected_count=expected,
                        suspicious_gaps=suspicious,
                        has_data=True,
                    ),
                    "expected_coverage": "cached range only; not the instrument's full history",
                    "missing_intervals": suspicious,
                    "data_quality_summary": {
                        "maximum_gap_severity": gaps["maximum_severity"],
                        "gap_count": gaps["gap_count"],
                    },
                }
            )
        return output

    # ------------------------------------------------------------------
    # Repair
    # ------------------------------------------------------------------
    def _note_request(self, symbol: str, timeframe: str) -> int:
        key = (symbol, timeframe)
        moment = time.time()
        with self._request_lock:
            bucket = self._request_counts[key]
            bucket.append(moment)
            while bucket and moment - bucket[0] > 3600:
                bucket.popleft()
            if len(self._request_counts) > 200:
                for stale_key in [k for k, v in self._request_counts.items() if not v][:50]:
                    self._request_counts.pop(stale_key, None)
            return len(bucket)

    def _priority(
        self, symbol: str, timeframe: str, start_epoch: int, end_epoch: int, frequency: int
    ) -> int:
        duration = int(TIMEFRAME_SECONDS[timeframe])
        span = max(0, end_epoch - start_epoch) // max(1, duration)
        return min(100, frequency * 10) + max(0, 50 - min(50, span // 10))

    def request_repair(
        self,
        symbol: str,
        timeframe: str,
        start: str,
        end: str,
        *,
        requested_by: str | None = None,
    ) -> dict[str, Any]:
        tf = normalize_timeframe(timeframe)
        start_epoch = int(parse_datetime(start, "start").timestamp())
        end_epoch = int(parse_datetime(end, "end").timestamp())
        if end_epoch <= start_epoch:
            raise InvalidRequestError("end must be later than start")
        max_seconds = int(self.settings.MAX_CANDLE_RANGE_DAYS) * 86400
        if end_epoch - start_epoch > max_seconds:
            raise InvalidRequestError(
                f"Candle range exceeds MAX_CANDLE_RANGE_DAYS ({self.settings.MAX_CANDLE_RANGE_DAYS})"
            )
        expected = expected_interval_count(start_epoch, end_epoch, tf)
        if expected > int(self.settings.HISTORY_REPAIR_MAX_CANDLES):
            raise InvalidRequestError(
                f"Repair range exceeds HISTORY_REPAIR_MAX_CANDLES ({self.settings.HISTORY_REPAIR_MAX_CANDLES})"
            )
        if repository.has_active_job(self.session_factory, symbol, tf, start_epoch, end_epoch):
            existing = repository.get_gaps(self.session_factory, symbol=symbol, timeframe=tf, limit=5)
            return {
                "job": {
                    "job_id": None,
                    "symbol": symbol,
                    "timeframe": tf,
                    "start_epoch": start_epoch,
                    "end_epoch": end_epoch,
                    "status": "SKIPPED",
                    "error": "duplicate active repair request",
                    "details": {"existing_gaps": len(existing)},
                },
                "queued": False,
                "duplicate": True,
            }
        frequency = self._note_request(symbol, tf)
        job = {
            "job_id": str(uuid.uuid4()),
            "symbol": symbol,
            "timeframe": tf,
            "start_epoch": start_epoch,
            "end_epoch": end_epoch,
            "status": "PENDING",
            "priority": self._priority(symbol, tf, start_epoch, end_epoch, frequency),
            "details": {
                "expected_candles": expected,
                "range": iso_range(start_epoch, end_epoch),
                "requested_by": requested_by or "local",
            },
        }
        created = repository.create_job(self.session_factory, job)
        queued = self._enqueue(job["priority"], str(job["job_id"]))
        if not queued and self._queue is not None:
            created = repository.update_job(
                self.session_factory,
                str(job["job_id"]),
                {
                    "status": "SKIPPED",
                    "error": "repair queue is full",
                    "completed_at": time.time(),
                },
            )
        elif not queued:
            # No worker in this process (tests/maintenance): the job remains
            # pollable and can be driven explicitly with process_repair_queue_once().
            details = dict(created.get("details") or {})
            details["manual_processing_required"] = True
            created = repository.update_job(
                self.session_factory,
                str(job["job_id"]),
                {"details": details},
            )
        record_event(
            self.session_factory,
            "history_repair",
            f"Repair requested for {symbol} {tf}",
            level="INFO",
            details={"job_id": job["job_id"], "queued": queued},
        )
        return {"job": created, "queued": queued, "duplicate": False}

    def _enqueue(self, priority: int, job_id: str) -> bool:
        if self._queue is None:
            # Tests and maintenance can still drive jobs explicitly.
            return False
        try:
            self._queue.put_nowait((int(priority), job_id))
            return True
        except asyncio.QueueFull:
            return False

    def process_repair_queue_once(self, limit: int | None = None) -> list[dict[str, Any]]:
        max_jobs = min(int(limit or self.settings.HISTORY_REPAIR_MAX_CONCURRENT), 8)
        claimed = repository.claim_jobs(
            self.session_factory,
            limit=max_jobs,
            now_epoch=time.time(),
        )
        return [self.process_job(str(job["job_id"])) for job in claimed]

    def process_job(self, job_id: str) -> dict[str, Any]:
        job = repository.get_job(self.session_factory, job_id)
        if job is None:
            return {"job_id": job_id, "status": "MISSING"}
        if job["status"] not in {"PENDING", "IN_PROGRESS"}:
            return job
        symbol = job["symbol"]
        tf = normalize_timeframe(job["timeframe"])
        start_epoch = int(job["start_epoch"])
        end_epoch = int(job["end_epoch"])
        expected = expected_interval_count(start_epoch, end_epoch, tf)
        start_iso = iso_range(start_epoch, end_epoch)["start"]
        end_iso = iso_range(start_epoch, end_epoch)["end"]
        try:
            fetched = self.candles.get_candles(
                symbol,
                tf,
                limit=min(int(self.settings.HISTORY_REPAIR_MAX_CANDLES), max(1, expected)),
                start=start_iso,
                end=end_iso,
            )
            checked = validate_candle_records(
                fetched.get("candles") or [],
                tf,
                future_tolerance_seconds=float(self.settings.DQ_FUTURE_TOLERANCE_SECONDS),
            )
            stored = {"inserted": 0, "updated": 0, "unchanged": 0, "corrections": 0}
            if checked["valid"]:
                stored = repository.upsert_candles(
                    self.session_factory, symbol, tf, checked["valid"], source="mt5"
                )
            in_range = [
                item
                for item in checked["valid"]
                if start_epoch <= int(item["epoch"]) <= end_epoch
            ]
            status = "UNRESOLVED"
            if len(in_range) >= expected and expected > 0:
                status = "REPAIRED"
            elif in_range:
                status = "PARTIALLY_REPAIRED"
            attempts = int(job.get("attempts") or 0)
            if status in {"REPAIRED", "PARTIALLY_REPAIRED"}:
                with self._stats_lock:
                    self._stats["repairs_completed"] += 1
                updated = repository.update_job(
                    self.session_factory,
                    job_id,
                    {
                        "status": status,
                        "fetched_count": len(in_range),
                        "stored_count": int(stored["inserted"]) + int(stored["updated"]),
                        "rejected_count": int(checked["invalid_count"]),
                        "completed_at": time.time(),
                        "error": None,
                    },
                )
                self._sync_gaps(symbol, tf, start_epoch, end_epoch, status)
            elif attempts < int(self.settings.HISTORY_REPAIR_MAX_RETRIES):
                delay = int(self.settings.HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS) * max(1, attempts)
                updated = repository.update_job(
                    self.session_factory,
                    job_id,
                    {
                        "status": "PENDING",
                        "fetched_count": len(in_range),
                        "stored_count": int(stored["inserted"]) + int(stored["updated"]),
                        "rejected_count": int(checked["invalid_count"]),
                        "next_attempt_at": time.time() + delay,
                        "error": "Broker returned no complete data for the requested range",
                    },
                )
            else:
                with self._stats_lock:
                    self._stats["repairs_failed"] += 1
                updated = repository.update_job(
                    self.session_factory,
                    job_id,
                    {
                        "status": "UNRESOLVED",
                        "fetched_count": len(in_range),
                        "stored_count": int(stored["inserted"]) + int(stored["updated"]),
                        "rejected_count": int(checked["invalid_count"]),
                        "completed_at": time.time(),
                        "error": "Broker did not provide the requested historical candles",
                    },
                )
                self._sync_gaps(symbol, tf, start_epoch, end_epoch, "UNRESOLVED")
            record_event(
                self.session_factory,
                "history_repair",
                f"Repair {job_id} finished as {updated['status'] if updated else status}",
                level="INFO",
                details={"job_id": job_id, "symbol": symbol, "timeframe": tf},
            )
            return updated or job
        except Exception as exc:
            attempts = int(job.get("attempts") or 0)
            if attempts < int(self.settings.HISTORY_REPAIR_MAX_RETRIES):
                delay = int(self.settings.HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS) * max(1, attempts)
                updates: dict[str, Any] = {
                    "status": "PENDING",
                    "next_attempt_at": time.time() + delay,
                    "error": _safe_error(exc),
                }
            else:
                with self._stats_lock:
                    self._stats["repairs_failed"] += 1
                updates = {
                    "status": "FAILED",
                    "completed_at": time.time(),
                    "error": _safe_error(exc),
                }
            updated = repository.update_job(self.session_factory, job_id, updates)
            record_event(
                self.session_factory,
                "history_repair",
                f"Repair {job_id} failed: {type(exc).__name__}",
                level="ERROR",
                details={"job_id": job_id},
            )
            return updated or job

    def _sync_gaps(
        self, symbol: str, timeframe: str, start_epoch: int, end_epoch: int, status: str
    ) -> None:
        gaps = repository.get_gaps(
            self.session_factory, symbol=symbol, timeframe=timeframe, limit=500
        )
        for gap in gaps:
            if int(gap["gap_end"]) < start_epoch or int(gap["gap_start"]) > end_epoch:
                continue
            if gap["status"] not in {"PENDING", "IN_PROGRESS"}:
                continue
            if status == "REPAIRED":
                repository.update_gap_status(
                    self.session_factory,
                    int(gap["gap_id"]),
                    "REPAIRED",
                    repaired=True,
                )
            elif status == "PARTIALLY_REPAIRED":
                repository.update_gap_status(
                    self.session_factory, int(gap["gap_id"]), "PARTIALLY_REPAIRED"
                )
            elif status == "UNRESOLVED":
                repository.update_gap_status(
                    self.session_factory,
                    int(gap["gap_id"]),
                    "UNRESOLVED",
                    attempts=int(gap["attempts"]) + 1,
                    error="Broker did not provide the requested historical candles",
                )

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    def job(self, job_id: str) -> dict[str, Any] | None:
        return repository.get_job(self.session_factory, job_id)

    def gaps(
        self,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        status: str | None = None,
        severity: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return repository.get_gaps(
            self.session_factory,
            symbol=symbol,
            timeframe=timeframe,
            status=status,
            severity=severity,
            limit=limit,
        )

    def stats(self, *, dry_run: bool = True) -> dict[str, Any]:
        result = repository.cache_stats(self.session_factory)
        try:
            result["database_size_bytes"] = int(self.settings.database_path.stat().st_size)
        except OSError:
            result["database_size_bytes"] = None
        with self._stats_lock:
            result.update(dict(self._stats))
        total_requests = self._stats["cache_hits"] + self._stats["cache_misses"]
        result["cache_hit_rate"] = (
            round(self._stats["cache_hits"] / total_requests, 4) if total_requests else None
        )
        result["migration"] = repository.migration_status(self.session_factory)
        result["maintenance"] = repository.maintenance(
            self.session_factory,
            retention_days=int(self.settings.HISTORY_CACHE_RETENTION_DAYS),
            max_per_series=int(self.settings.HISTORY_CACHE_MAX_CANDLES_PER_SERIES),
            max_total=int(self.settings.HISTORY_CACHE_MAX_TOTAL_CANDLES),
            dry_run=bool(dry_run),
        )
        result["queue"] = {
            "enabled": self._queue is not None,
            "max_size": int(self.settings.HISTORY_REPAIR_QUEUE_MAX),
            "workers": len(self._workers),
        }
        return result

    def maintenance(self, *, dry_run: bool = True) -> dict[str, Any]:
        return repository.maintenance(
            self.session_factory,
            retention_days=int(self.settings.HISTORY_CACHE_RETENTION_DAYS),
            max_per_series=int(self.settings.HISTORY_CACHE_MAX_CANDLES_PER_SERIES),
            max_total=int(self.settings.HISTORY_CACHE_MAX_TOTAL_CANDLES),
            dry_run=bool(dry_run),
        )

    @property
    def cache_enabled(self) -> bool:
        return bool(self.settings.HISTORY_CACHE_ENABLED)


__all__ = ["HistoricalDataService"]
