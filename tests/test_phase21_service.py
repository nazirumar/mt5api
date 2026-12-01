"""Phase 21 cache, validation, gap, and repair service tests (mocked MT5 only)."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.database.session import create_database
from app.history import repository
from app.history.common import validate_candle_records
from app.history.service import HistoricalDataService
from app.mt5.candles import CandleService
from app.mt5.clock import BrokerClock
from app.mt5.connection import MT5ConnectionManager


def make_rates(epochs: list[int], step: int = 300) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            time=int(epoch),
            open=1.1000 + index * 0.0001,
            high=1.1020 + index * 0.0001,
            low=1.0980 + index * 0.0001,
            close=1.1010 + index * 0.0001,
            tick_volume=100 + index,
            real_volume=0,
            spread=12,
        )
        for index, epoch in enumerate(epochs)
    ]


def aligned_epochs(count: int, *, end: int | None = None, step: int = 300) -> list[int]:
    latest = end or int(time.time() // step * step)
    return [latest - (count - index) * step for index in range(count)]


def as_candle_dicts(rates: list[SimpleNamespace]) -> list[dict]:
    """Convert fake MT5 rate objects to the normalized dict shape used by MT5 services."""
    return [
        {
            "epoch": int(rate.time),
            "time": int(rate.time),
            "open": rate.open,
            "high": rate.high,
            "low": rate.low,
            "close": rate.close,
            "tick_volume": rate.tick_volume,
            "real_volume": rate.real_volume,
            "spread": rate.spread,
        }
        for rate in rates
    ]


@pytest.fixture
def service(settings, fake_mt5):
    database = create_database(settings)
    manager = MT5ConnectionManager(settings, mt5_module=fake_mt5)
    assert manager.initialize() is True
    candles = CandleService(manager, settings, BrokerClock(settings))
    return HistoricalDataService(settings, candles, database["session_factory"])


def test_validation_rejects_bad_records_without_altering_values():
    now = int(time.time())
    records = [
        {"epoch": now - 600, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1},
        {"epoch": now - 300, "open": 1.0, "high": 0.9, "low": 1.1, "close": 1.2},
        {"epoch": now + 3600, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05},
        {"epoch": "not-a-time", "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05},
    ]
    result = validate_candle_records(records, "M5", now_epoch=now)
    assert result["valid_count"] == 1
    assert result["invalid_count"] == 3
    assert result["valid"][0]["open"] == 1.0
    assert any("invalid_ohlc_relationship" in item["reasons"] for item in result["rejected"])
    assert any("future_candle" in item["reasons"] for item in result["rejected"])
    assert any("invalid_timestamp" in item["reasons"] for item in result["rejected"])


def test_validation_deduplicates_by_epoch():
    epoch = int(time.time() // 300 * 300) - 300
    item = {"epoch": epoch, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05}
    result = validate_candle_records([item, dict(item)], "M5")
    assert result["valid_count"] == 1
    assert result["valid"][0]["epoch"] == epoch


def test_validation_reports_duplicates_and_reordering_for_compatibility_warnings():
    now = int(time.time())
    newer = {"epoch": now - 300, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05}
    older = {"epoch": now - 600, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.04}
    result = validate_candle_records([newer, older, dict(newer)], "M5", now_epoch=now)
    assert result["valid_count"] == 2
    assert result["duplicate_count"] == 1
    assert result["reordered"] is True
    assert [item["epoch"] for item in result["valid"]] == [now - 600, now - 300]


def test_repository_upsert_is_idempotent_and_records_corrections(service: HistoricalDataService):
    epochs = aligned_epochs(5)
    valid = validate_candle_records(as_candle_dicts(make_rates(epochs)), "M5")["valid"]
    first = repository.upsert_candles(service.session_factory, "EURUSDm", "M5", valid)
    second = repository.upsert_candles(service.session_factory, "EURUSDm", "M5", valid)
    assert first["inserted"] == 5
    assert second["inserted"] == 0
    assert second["unchanged"] == 5

    corrected = [dict(item) for item in valid]
    corrected[0]["close"] = 9.999
    third = repository.upsert_candles(service.session_factory, "EURUSDm", "M5", corrected)
    assert third["corrections"] == 1
    rows = repository.get_candles(service.session_factory, "EURUSDm", "M5")
    assert len(rows) == 5
    assert rows[0]["close"] == 9.999


def test_retrieval_fetches_then_serves_cache_hit(service: HistoricalDataService, settings, fake_mt5):
    limit = 20
    fake_mt5.copy_rates_from_pos = lambda symbol, tf, pos, count: make_rates(
        aligned_epochs(min(count, 20), step=60), step=60
    )
    first = service.retrieve("EURUSDm", "M1", limit)
    assert first["metadata"]["fetch_occurred"] is True
    assert first["metadata"]["data_source"] in {"MT5", "MIXED"}
    assert 0 < first["result"]["count"] <= limit

    second = service.retrieve("EURUSDm", "M1", limit)
    assert second["metadata"]["cache_hit"] is True
    assert second["metadata"]["data_source"] == "CACHE"
    assert second["metadata"]["fetch_occurred"] is False
    assert second["result"]["candles"] == first["result"]["candles"]


def test_retrieval_falls_back_to_cache_on_mt5_failure(service: HistoricalDataService, fake_mt5):
    fake_mt5.copy_rates_from_pos = lambda symbol, tf, pos, count: make_rates(
        aligned_epochs(min(count, 20), step=60), step=60
    )
    first = service.retrieve("EURUSDm", "M1", 30)
    assert first["result"]["candles"]

    def broken(*args, **kwargs):
        raise RuntimeError("broker history unavailable")

    fake_mt5.copy_rates_from_pos = broken
    second = service.retrieve("EURUSDm", "M1", 30)
    assert second["result"]["candles"]
    assert second["metadata"]["data_source"] == "CACHE"
    assert second["metadata"]["fetch_error"]
    assert second["metadata"]["warnings"]


def test_retrieval_without_cache_preserves_mt5_error(service: HistoricalDataService, fake_mt5):
    def broken(*args, **kwargs):
        raise RuntimeError("broker history unavailable")

    fake_mt5.copy_rates_from_pos = broken
    with pytest.raises(Exception):
        service.retrieve("EURUSDm", "M1", 20)


def test_retrieval_never_fabricates_when_broker_returns_nothing(service: HistoricalDataService, fake_mt5):
    fake_mt5.copy_rates_from_pos = lambda symbol, tf, pos, count: []
    result = service.retrieve("EURUSDm", "M1", 5)
    assert result["result"]["candles"] == []
    assert repository.cache_stats(service.session_factory)["total_cached_candles"] == 0


def test_stream_ingestion_persists_verified_stream_candle(service: HistoricalDataService):
    epoch = int(time.time() // 300 * 300) - 300
    candle = {"epoch": epoch, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05}
    stored = service.store_stream_candle("EURUSDm", "M5", candle)
    assert stored["inserted"] == 1
    rows = repository.get_candles(service.session_factory, "EURUSDm", "M5")
    assert rows[0]["source"] == "stream"
    assert rows[0]["epoch"] == epoch


def _weekday_base() -> int:
    moment = datetime(2026, 1, 5, 7, 0, tzinfo=timezone.utc)  # Monday, active window
    return int(moment.timestamp())


def test_gap_detection_persists_suspicious_and_expected_gaps(service: HistoricalDataService):
    base = _weekday_base()
    # Inside the active UTC window with one missing M5 candle: suspicious.
    active = [base + index * 300 for index in range(6) if index != 3]
    # Saturday: expected weekend closure, not a data defect.
    weekend_base = int(datetime(2026, 1, 10, 10, 0, tzinfo=timezone.utc).timestamp())
    weekend = [weekend_base + index * 300 for index in range(6) if index != 3]
    # Separate symbols keep the inter-series boundary from creating a third gap.
    repository.upsert_candles(
        service.session_factory, "EURUSDm", "M5",
        validate_candle_records(as_candle_dicts(make_rates(sorted(active))), "M5")["valid"],
    )
    repository.upsert_candles(
        service.session_factory, "GBPUSDm", "M5",
        validate_candle_records(as_candle_dicts(make_rates(sorted(weekend))), "M5")["valid"],
    )

    active_result = service.detect_gaps("EURUSDm", "M5")
    weekend_result = service.detect_gaps("GBPUSDm", "M5")
    assert active_result["suspicious_gap_count"] == 1
    assert weekend_result["suspicious_gap_count"] == 0
    active_statuses = {gap["classification"]: gap["status"] for gap in active_result["gaps"]}
    weekend_statuses = {gap["classification"]: gap["status"] for gap in weekend_result["gaps"]}
    assert active_statuses["SUSPICIOUS"] == "PENDING"
    assert weekend_statuses["EXPECTED"] == "SKIPPED"
    assert len(service.gaps(status="PENDING")) == 1
    assert len(service.gaps(status="SKIPPED")) == 1


def test_coverage_reports_cached_range_not_full_broker_history(service: HistoricalDataService):
    epochs = aligned_epochs(10, step=60)
    repository.upsert_candles(
        service.session_factory, "GBPUSDm", "M1",
        validate_candle_records(as_candle_dicts(make_rates(epochs, step=60)), "M1")["valid"],
    )
    row = service.coverage("GBPUSDm", "M1")[0]
    assert row["coverage_status"] in {"COMPLETE", "PARTIAL", "GAPS_DETECTED"}
    assert row["expected_coverage"] == "cached range only; not the instrument's full history"
    assert row["earliest_cached_epoch"] == epochs[0]
    assert row["latest_cached_epoch"] == epochs[-1]


def test_repair_stores_only_broker_data_and_closes_gap(service: HistoricalDataService, fake_mt5):
    base = _weekday_base()
    epochs = [base + index * 300 for index in range(6) if index != 3]
    repository.upsert_candles(
        service.session_factory, "EURUSDm", "M5",
        validate_candle_records(as_candle_dicts(make_rates(sorted(epochs))), "M5")["valid"],
    )
    service.detect_gaps("EURUSDm", "M5")
    start = datetime.fromtimestamp(base, timezone.utc).isoformat().replace("+00:00", "Z")
    end = datetime.fromtimestamp(base + 5 * 300, timezone.utc).isoformat().replace("+00:00", "Z")
    fake_mt5.copy_rates_range = lambda symbol, tf, start_dt, end_dt: make_rates(
        [base + index * 300 for index in range(6)]
    )
    request = service.request_repair("EURUSDm", "M5", start, end)
    assert request["queued"] is False  # background disabled; explicit drive below
    jobs = service.process_repair_queue_once()
    assert jobs and jobs[0]["status"] in {"REPAIRED", "PARTIALLY_REPAIRED"}
    job = service.job(request["job"]["job_id"])
    assert job["stored_count"] >= 1
    assert job["error"] is None
    assert service.gaps(status="REPAIRED")


def test_repair_unresolved_after_bounded_retries(service: HistoricalDataService, settings, fake_mt5):
    settings.HISTORY_REPAIR_MAX_RETRIES = 2
    settings.HISTORY_REPAIR_RETRY_COOLDOWN_SECONDS = 0
    base = _weekday_base()
    start = datetime.fromtimestamp(base, timezone.utc).isoformat().replace("+00:00", "Z")
    end = datetime.fromtimestamp(base + 5 * 300, timezone.utc).isoformat().replace("+00:00", "Z")
    fake_mt5.copy_rates_range = lambda symbol, tf, start_dt, end_dt: []
    request = service.request_repair("EURUSDm", "M5", start, end)
    first = service.process_repair_queue_once()[0]
    assert first["status"] == "PENDING"
    assert first["next_attempt_at"] is not None
    second = service.process_repair_queue_once()[0]
    assert second["status"] == "UNRESOLVED"
    assert "did not provide" in second["error"]
    assert service.job(request["job"]["job_id"])["status"] == "UNRESOLVED"


def test_repair_rejects_oversized_range_and_duplicates(service: HistoricalDataService, settings):
    from app.core.exceptions import InvalidRequestError

    base = _weekday_base()
    start = datetime.fromtimestamp(base, timezone.utc).isoformat().replace("+00:00", "Z")
    too_late = datetime.fromtimestamp(base + 2000 * 300, timezone.utc).isoformat().replace("+00:00", "Z")
    with pytest.raises(InvalidRequestError):
        service.request_repair("EURUSDm", "M5", start, too_late)
    with pytest.raises(InvalidRequestError):
        service.request_repair("EURUSDm", "M5", too_late, start)

    end = datetime.fromtimestamp(base + 5 * 300, timezone.utc).isoformat().replace("+00:00", "Z")
    first = service.request_repair("EURUSDm", "M5", start, end)
    duplicate = service.request_repair("EURUSDm", "M5", start, end)
    assert first["queued"] is False
    assert duplicate["duplicate"] is True
    assert duplicate["job"]["job_id"] is None


def test_repair_priority_is_deterministic(service: HistoricalDataService):
    base = _weekday_base()
    end = base + 5 * 300
    low = service._priority("EURUSDm", "M5", base, end, 1)
    high = service._priority("EURUSDm", "M5", base, end, 5)
    assert high > low
    assert service._priority("EURUSDm", "M5", base, base + 100 * 300, 1) < low


def test_maintenance_is_dry_run_by_default(service: HistoricalDataService, settings):
    old = int(time.time()) - 10 * 86400
    repository.upsert_candles(
        service.session_factory, "EURUSDm", "M5",
        validate_candle_records(
            as_candle_dicts(make_rates([old])), "M5", now_epoch=time.time()
        )["valid"],
    )
    settings.HISTORY_CACHE_RETENTION_DAYS = 1
    dry = service.maintenance(dry_run=True)
    assert dry["enabled"] is True
    assert dry["old_candidates"] == 1
    assert dry["deleted"] == 0
    assert repository.cache_stats(service.session_factory)["total_cached_candles"] == 1
    applied = service.maintenance(dry_run=False)
    assert applied["deleted"] >= 1
    assert repository.cache_stats(service.session_factory)["total_cached_candles"] == 0


def test_cache_stats_include_schema_and_counters(service: HistoricalDataService):
    stats = service.stats(dry_run=True)
    assert stats["migration"]["version"].endswith("history-v1")
    assert stats["total_cached_candles"] >= 0
    assert stats["cache_hits"] == 0
    assert stats["queue"]["enabled"] is False


def test_repair_worker_lifecycle_is_bounded(service: HistoricalDataService, settings):
    assert service.stats()["queue"]["enabled"] is False
    settings.DISABLE_BACKGROUND = False

    async def run():
        await service.start()
        queue = service.stats()["queue"]
        assert queue["enabled"] is True
        assert queue["workers"] == settings.HISTORY_REPAIR_MAX_CONCURRENT
        await service.stop()
        assert service.stats()["queue"]["enabled"] is False

    asyncio.run(run())


def test_repair_queue_cap_marks_new_job_skipped(service: HistoricalDataService):
    service._queue = asyncio.Queue(maxsize=1)
    try:
        base = _weekday_base()
        start = datetime.fromtimestamp(base, timezone.utc).isoformat().replace("+00:00", "Z")
        first_end = datetime.fromtimestamp(base + 5 * 300, timezone.utc).isoformat().replace("+00:00", "Z")
        second_end = datetime.fromtimestamp(base + 10 * 300, timezone.utc).isoformat().replace("+00:00", "Z")
        first = service.request_repair("EURUSDm", "M5", start, first_end)
        second = service.request_repair("EURUSDm", "M5", start, second_end)
        assert first["queued"] is True
        assert second["queued"] is False
        assert service.job(second["job"]["job_id"])["status"] == "SKIPPED"
    finally:
        service._queue = None


def test_identical_fetches_are_deduplicated(service: HistoricalDataService):
    calls: list[int] = []
    lock = threading.Lock()
    started = threading.Event()

    def fetcher():
        with lock:
            calls.append(1)
        started.set()
        time.sleep(0.05)
        return {"candles": []}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(service._fetch_with_dedupe, ("dedupe",), fetcher) for _ in range(2)]
        assert started.wait(timeout=2)
        assert all(future.result(timeout=2) == {"candles": []} for future in futures)
    assert len(calls) == 1
