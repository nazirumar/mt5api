"""Bounded SQLite persistence helpers for the Phase 21 history cache."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..database.migrations import HISTORY_SCHEMA_VERSION
from ..database.models import HistoricalCandle, HistoryGap, HistoryRepairJob, SchemaMigration

_CANDLE_FIELDS = (
    "epoch",
    "open",
    "high",
    "low",
    "close",
    "tick_volume",
    "real_volume",
    "spread",
    "completed",
    "source",
    "quality_status",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _epoch_to_datetime(epoch: float | int) -> datetime:
    return datetime.fromtimestamp(float(epoch), timezone.utc)


def _candle_to_dict(row: HistoricalCandle) -> dict[str, Any]:
    return {
        "time": _epoch_to_datetime(row.epoch).isoformat().replace("+00:00", "Z"),
        "epoch": int(row.epoch),
        "open": float(row.open),
        "high": float(row.high),
        "low": float(row.low),
        "close": float(row.close),
        "tick_volume": int(row.tick_volume or 0),
        "real_volume": None if row.real_volume is None else int(row.real_volume),
        "spread": int(row.spread or 0),
        "completed": bool(row.completed),
        "source": row.source,
        "retrieved_at": row.retrieved_at.isoformat() if row.retrieved_at else None,
        "verified_at": row.verified_at.isoformat() if row.verified_at else None,
        "quality_status": row.quality_status,
    }


def _job_to_dict(row: HistoryRepairJob) -> dict[str, Any]:
    def stamp(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    return {
        "job_id": row.id,
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "start_epoch": int(row.start_epoch),
        "end_epoch": int(row.end_epoch),
        "status": row.status,
        "priority": int(row.priority or 0),
        "requested_at": stamp(row.requested_at),
        "started_at": stamp(row.started_at),
        "updated_at": stamp(row.updated_at),
        "completed_at": stamp(row.completed_at),
        "fetched_count": int(row.fetched_count or 0),
        "stored_count": int(row.stored_count or 0),
        "rejected_count": int(row.rejected_count or 0),
        "attempts": int(row.attempts or 0),
        "next_attempt_at": row.next_attempt_at,
        "error": row.error,
        "details": row.details or {},
    }


def _gap_to_dict(row: HistoryGap) -> dict[str, Any]:
    def stamp(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    return {
        "gap_id": row.id,
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "gap_start": int(row.gap_start),
        "gap_end": int(row.gap_end),
        "gap_start_time": _epoch_to_datetime(row.gap_start).isoformat().replace("+00:00", "Z"),
        "gap_end_time": _epoch_to_datetime(row.gap_end).isoformat().replace("+00:00", "Z"),
        "expected_count": int(row.expected_count or 0),
        "missing_count": int(row.missing_count or 0),
        "severity": row.severity,
        "classification": row.classification,
        "status": row.status,
        "detected_at": stamp(row.detected_at),
        "repaired_at": stamp(row.repaired_at),
        "attempts": int(row.attempts or 0),
        "last_error": row.last_error,
        "details": row.details or {},
    }


def upsert_candles(
    session_factory: Any,
    symbol: str,
    timeframe: str,
    candles: Iterable[Mapping[str, Any]],
    *,
    source: str = "mt5",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Insert or correct valid candles in one short transaction."""
    rows = [dict(item) for item in candles]
    if not rows:
        return {"inserted": 0, "updated": 0, "unchanged": 0, "corrections": 0}
    retrieved_at = now or _now()
    values = []
    for item in rows:
        values.append(
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "epoch": int(item["epoch"]),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "tick_volume": int(item.get("tick_volume") or 0),
                "real_volume": None if item.get("real_volume") is None else int(item["real_volume"]),
                "spread": int(item.get("spread") or 0),
                "completed": bool(item.get("completed", False)),
                "source": str(item.get("source") or source)[:16],
                "retrieved_at": retrieved_at,
                "verified_at": retrieved_at,
                "quality_status": str(item.get("quality_status") or "OK")[:16],
            }
        )

    with session_factory() as session:
        epochs = [row["epoch"] for row in values]
        existing = {
            int(row.epoch): row
            for row in session.scalars(
                select(HistoricalCandle).where(
                    HistoricalCandle.symbol == symbol,
                    HistoricalCandle.timeframe == timeframe,
                    HistoricalCandle.epoch.in_(epochs),
                )
            ).all()
        }
        inserted = sum(1 for row in values if row["epoch"] not in existing)
        corrections = 0
        unchanged = 0
        for row in values:
            previous = existing.get(row["epoch"])
            if previous is None:
                continue
            changed = any(
                float(previous.__dict__[field]) != float(row[field])
                if field in {"open", "high", "low", "close"}
                else previous.__dict__[field] != row[field]
                for field in _CANDLE_FIELDS
            )
            if changed:
                corrections += 1
            else:
                unchanged += 1
        statement = sqlite_insert(HistoricalCandle).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=["symbol", "timeframe", "epoch"],
            set_={
                "open": statement.excluded.open,
                "high": statement.excluded.high,
                "low": statement.excluded.low,
                "close": statement.excluded.close,
                "tick_volume": statement.excluded.tick_volume,
                "real_volume": statement.excluded.real_volume,
                "spread": statement.excluded.spread,
                "completed": statement.excluded.completed,
                "source": statement.excluded.source,
                "retrieved_at": statement.excluded.retrieved_at,
                "verified_at": statement.excluded.verified_at,
                "quality_status": statement.excluded.quality_status,
            },
        )
        session.execute(statement)
        session.commit()
    return {
        "inserted": inserted,
        "updated": corrections,
        "unchanged": unchanged,
        "corrections": corrections,
    }


def get_candles(
    session_factory: Any,
    symbol: str,
    timeframe: str,
    *,
    start_epoch: int | None = None,
    end_epoch: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Read a bounded chronological candle slice from the indexed cache."""
    conditions = [
        HistoricalCandle.symbol == symbol,
        HistoricalCandle.timeframe == timeframe,
    ]
    if start_epoch is not None:
        conditions.append(HistoricalCandle.epoch >= int(start_epoch))
    if end_epoch is not None:
        conditions.append(HistoricalCandle.epoch <= int(end_epoch))
    query = (
        select(HistoricalCandle)
        .where(*conditions)
        .order_by(HistoricalCandle.epoch.desc())
    )
    if limit is not None:
        query = query.limit(max(1, min(int(limit), 5_000)))
    with session_factory() as session:
        rows = list(session.scalars(query).all())
    rows.reverse()
    return [_candle_to_dict(row) for row in rows]


def coverage(
    session_factory: Any,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return bounded per-series coverage metadata."""
    conditions = []
    if symbol:
        conditions.append(HistoricalCandle.symbol == symbol)
    if timeframe:
        conditions.append(HistoricalCandle.timeframe == timeframe)
    query = (
        select(
            HistoricalCandle.symbol,
            HistoricalCandle.timeframe,
            func.count(HistoricalCandle.id).label("count"),
            func.min(HistoricalCandle.epoch).label("earliest"),
            func.max(HistoricalCandle.epoch).label("latest"),
            func.max(HistoricalCandle.retrieved_at).label("last_update"),
            func.max(HistoricalCandle.verified_at).label("last_success"),
        )
        .group_by(HistoricalCandle.symbol, HistoricalCandle.timeframe)
        .order_by(HistoricalCandle.symbol, HistoricalCandle.timeframe)
    )
    if conditions:
        query = query.where(*conditions)
    moment = now or _now()
    output: list[dict[str, Any]] = []
    with session_factory() as session:
        for row in session.execute(query).all():
            last_update = row.last_update
            age = None
            if last_update is not None:
                if last_update.tzinfo is None:
                    last_update = last_update.replace(tzinfo=timezone.utc)
                age = max(0.0, (moment - last_update).total_seconds())
            output.append(
                {
                    "symbol": row.symbol,
                    "timeframe": row.timeframe,
                    "cached_candles": int(row.count),
                    "earliest_cached_epoch": int(row.earliest),
                    "latest_cached_epoch": int(row.latest),
                    "earliest_cached": _epoch_to_datetime(row.earliest).isoformat().replace("+00:00", "Z"),
                    "latest_cached": _epoch_to_datetime(row.latest).isoformat().replace("+00:00", "Z"),
                    "last_update": last_update.isoformat() if last_update else None,
                    "last_success": row.last_success.isoformat() if row.last_success else None,
                    "cache_age_seconds": age,
                }
            )
    return output


def cache_stats(session_factory: Any) -> dict[str, Any]:
    with session_factory() as session:
        total = int(session.scalar(select(func.count(HistoricalCandle.id))) or 0)
        symbols = int(session.scalar(select(func.count(func.distinct(HistoricalCandle.symbol)))) or 0)
        timeframes = int(
            session.scalar(select(func.count(func.distinct(HistoricalCandle.timeframe)))) or 0
        )
        earliest = session.scalar(select(func.min(HistoricalCandle.epoch)))
        latest = session.scalar(select(func.max(HistoricalCandle.epoch)))
        gaps = int(session.scalar(select(func.count(HistoryGap.id))) or 0)
        jobs = int(session.scalar(select(func.count(HistoryRepairJob.id))) or 0)
    return {
        "total_cached_candles": total,
        "symbol_count": symbols,
        "timeframe_count": timeframes,
        "earliest_cached_epoch": int(earliest) if earliest is not None else None,
        "latest_cached_epoch": int(latest) if latest is not None else None,
        "gap_records": gaps,
        "repair_jobs": jobs,
    }


def migration_status(session_factory: Any) -> dict[str, Any]:
    with session_factory() as session:
        applied = session.get(SchemaMigration, HISTORY_SCHEMA_VERSION) is not None
    return {"version": HISTORY_SCHEMA_VERSION, "applied": applied}


def upsert_gap(
    session_factory: Any, gap: Mapping[str, Any], *, preserve_status: bool = False
) -> dict[str, Any]:
    values = {
        "symbol": str(gap["symbol"]),
        "timeframe": str(gap["timeframe"]),
        "gap_start": int(gap["gap_start"]),
        "gap_end": int(gap["gap_end"]),
        "expected_count": int(gap.get("expected_count") or 0),
        "missing_count": int(gap.get("missing_count") or 0),
        "severity": str(gap.get("severity") or "UNKNOWN"),
        "classification": str(gap.get("classification") or "UNKNOWN"),
        "status": str(gap.get("status") or "PENDING"),
        "details": dict(gap.get("details") or {}),
    }
    with session_factory() as session:
        existing = session.scalar(
            select(HistoryGap).where(
                HistoryGap.symbol == values["symbol"],
                HistoryGap.timeframe == values["timeframe"],
                HistoryGap.gap_start == values["gap_start"],
                HistoryGap.gap_end == values["gap_end"],
            )
        )
        if existing is None:
            row = HistoryGap(**values, detected_at=_now())
            session.add(row)
            session.commit()
            session.refresh(row)
            return _gap_to_dict(row)
        for key, value in values.items():
            if key in {"symbol", "timeframe", "gap_start", "gap_end"}:
                continue
            if preserve_status and key == "status":
                continue
            setattr(existing, key, value)
        existing.detected_at = _now()
        session.commit()
        session.refresh(existing)
        return _gap_to_dict(existing)


def get_gaps(
    session_factory: Any,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    status: str | None = None,
    severity: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    conditions = []
    if symbol:
        conditions.append(HistoryGap.symbol == symbol)
    if timeframe:
        conditions.append(HistoryGap.timeframe == timeframe)
    if status:
        conditions.append(HistoryGap.status == status.upper())
    if severity:
        conditions.append(HistoryGap.severity == severity.upper())
    query = (
        select(HistoryGap)
        .where(*conditions)
        .order_by(HistoryGap.detected_at.desc(), HistoryGap.id.desc())
        .limit(max(1, min(int(limit), 2_000)))
    )
    with session_factory() as session:
        rows = list(session.scalars(query).all())
    return [_gap_to_dict(row) for row in rows]


def update_gap_status(
    session_factory: Any,
    gap_id: int,
    status: str,
    *,
    attempts: int | None = None,
    error: str | None = None,
    repaired: bool = False,
) -> dict[str, Any] | None:
    with session_factory() as session:
        row = session.get(HistoryGap, int(gap_id))
        if row is None:
            return None
        row.status = status.upper()
        if attempts is not None:
            row.attempts = int(attempts)
        if error is not None:
            row.last_error = str(error)[:1000]
        if repaired:
            row.repaired_at = _now()
        session.commit()
        session.refresh(row)
        return _gap_to_dict(row)


def create_job(session_factory: Any, job: Mapping[str, Any]) -> dict[str, Any]:
    row = HistoryRepairJob(
        id=str(job["job_id"]),
        symbol=str(job["symbol"]),
        timeframe=str(job["timeframe"]),
        start_epoch=int(job["start_epoch"]),
        end_epoch=int(job["end_epoch"]),
        status=str(job.get("status") or "PENDING"),
        priority=int(job.get("priority") or 0),
        requested_at=_now(),
        updated_at=_now(),
        attempts=0,
        details=dict(job.get("details") or {}),
    )
    with session_factory() as session:
        session.add(row)
        session.commit()
        session.refresh(row)
    return _job_to_dict(row)


def get_job(session_factory: Any, job_id: str) -> dict[str, Any] | None:
    with session_factory() as session:
        row = session.get(HistoryRepairJob, str(job_id))
        return _job_to_dict(row) if row is not None else None


def has_active_job(
    session_factory: Any, symbol: str, timeframe: str, start_epoch: int, end_epoch: int
) -> bool:
    with session_factory() as session:
        row = session.scalar(
            select(HistoryRepairJob.id).where(
                HistoryRepairJob.symbol == symbol,
                HistoryRepairJob.timeframe == timeframe,
                HistoryRepairJob.start_epoch == int(start_epoch),
                HistoryRepairJob.end_epoch == int(end_epoch),
                HistoryRepairJob.status.in_(["PENDING", "IN_PROGRESS"]),
            )
        )
    return row is not None


def claim_jobs(
    session_factory: Any, *, limit: int, now_epoch: float
) -> list[dict[str, Any]]:
    query = (
        select(HistoryRepairJob)
        .where(
            HistoryRepairJob.status == "PENDING",
            (HistoryRepairJob.next_attempt_at.is_(None))
            | (HistoryRepairJob.next_attempt_at <= float(now_epoch)),
        )
        .order_by(HistoryRepairJob.priority.desc(), HistoryRepairJob.requested_at.asc())
        .limit(max(1, min(int(limit), 8)))
    )
    with session_factory() as session:
        rows = list(session.scalars(query).all())
        for row in rows:
            row.status = "IN_PROGRESS"
            row.started_at = row.started_at or _now()
            row.updated_at = _now()
            row.attempts = int(row.attempts or 0) + 1
            row.next_attempt_at = None
        if rows:
            session.commit()
        return [_job_to_dict(row) for row in rows]


def update_job(
    session_factory: Any, job_id: str, updates: Mapping[str, Any]
) -> dict[str, Any] | None:
    allowed = {
        "status",
        "priority",
        "fetched_count",
        "stored_count",
        "rejected_count",
        "attempts",
        "next_attempt_at",
        "error",
        "details",
        "completed_at",
    }
    with session_factory() as session:
        row = session.get(HistoryRepairJob, str(job_id))
        if row is None:
            return None
        for key, value in updates.items():
            if key in allowed:
                if key == "completed_at" and value is not None:
                    row.completed_at = _epoch_to_datetime(value)
                elif key == "details":
                    row.details = dict(value or {})
                else:
                    setattr(row, key, value)
        row.updated_at = _now()
        session.commit()
        session.refresh(row)
        return _job_to_dict(row)


def maintenance(
    session_factory: Any,
    *,
    retention_days: int,
    max_per_series: int,
    max_total: int,
    dry_run: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Bounded, indexed retention cleanup. Disabled when retention_days == 0."""
    if int(retention_days) <= 0:
        return {
            "enabled": False,
            "dry_run": bool(dry_run),
            "retention_days": int(retention_days),
            "deleted": 0,
        }
    moment = now or _now()
    cutoff = int((moment - timedelta(days=int(retention_days))).timestamp())
    with session_factory() as session:
        old_count = int(
            session.scalar(
                select(func.count(HistoricalCandle.id)).where(HistoricalCandle.epoch < cutoff)
            )
            or 0
        )
        if not dry_run and old_count:
            session.execute(
                delete(HistoricalCandle).where(HistoricalCandle.epoch < cutoff)
            )
        series_rows = session.execute(
            select(
                HistoricalCandle.symbol,
                HistoricalCandle.timeframe,
                func.count(HistoricalCandle.id).label("count"),
            ).group_by(HistoricalCandle.symbol, HistoricalCandle.timeframe)
        ).all()
        excess = sum(max(0, int(row.count) - int(max_per_series)) for row in series_rows)
        total = int(session.scalar(select(func.count(HistoricalCandle.id))) or 0)
        global_excess = max(0, total - int(max_total))
        if not dry_run:
            for row in series_rows:
                count = int(row.count)
                if count <= int(max_per_series):
                    continue
                remove = count - int(max_per_series)
                ids = list(
                    session.scalars(
                        select(HistoricalCandle.id)
                        .where(
                            HistoricalCandle.symbol == row.symbol,
                            HistoricalCandle.timeframe == row.timeframe,
                        )
                        .order_by(HistoricalCandle.epoch.asc())
                        .limit(remove)
                    ).all()
                )
                if ids:
                    session.execute(delete(HistoricalCandle).where(HistoricalCandle.id.in_(ids)))
            if global_excess:
                ids = list(
                    session.scalars(
                        select(HistoricalCandle.id)
                        .order_by(HistoricalCandle.epoch.asc())
                        .limit(global_excess)
                    ).all()
                )
                if ids:
                    session.execute(delete(HistoricalCandle).where(HistoricalCandle.id.in_(ids)))
        session.commit()
    return {
        "enabled": True,
        "dry_run": bool(dry_run),
        "retention_days": int(retention_days),
        "old_candidates": old_count,
        "series_excess_candidates": int(excess),
        "global_excess_candidates": int(global_excess),
        "deleted": 0 if dry_run else old_count + excess + global_excess,
    }


__all__ = [
    "cache_stats",
    "claim_jobs",
    "coverage",
    "create_job",
    "get_candles",
    "get_gaps",
    "get_job",
    "has_active_job",
    "maintenance",
    "migration_status",
    "update_gap_status",
    "update_job",
    "upsert_candles",
    "upsert_gap",
]
