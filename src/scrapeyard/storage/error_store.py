"""SQLite-backed implementation of the ErrorStore protocol."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import cast

from scrapeyard.common.dt import fmt_dt, parse_dt
from scrapeyard.models.job import (
    ActionTaken,
    BudgetErrorDetails,
    ErrorFilters,
    ErrorRecord,
    ErrorType,
)
from scrapeyard.storage.database import db_transaction, get_db
from scrapeyard.storage.types import CleanupBacklogSnapshot

logger = logging.getLogger(__name__)

_ERROR_SELECT_COLUMNS = (
    "id",
    "job_id",
    "run_id",
    "project",
    "target_url",
    "attempt",
    "timestamp",
    "error_type",
    "http_status",
    "fetcher_used",
    "error_message",
    "selectors_matched",
    "action_taken",
    "resolved",
)


def _build_query_errors_query(
    filters: ErrorFilters,
    limit: int | None,
    offset: int,
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []

    if filters.project is not None:
        # With a job_id, the unary + keeps the planner on the narrower
        # (job_id, timestamp) index instead of scanning the whole project.
        clauses.append("+project = ?" if filters.job_id is not None else "project = ?")
        params.append(filters.project)
    if filters.job_id is not None:
        clauses.append("job_id = ?")
        params.append(filters.job_id)
    if filters.since is not None:
        clauses.append("timestamp >= ?")
        params.append(fmt_dt(filters.since))
    if filters.error_type is not None:
        clauses.append("error_type = ?")
        params.append(filters.error_type.value)

    sql = f"SELECT {', '.join(_ERROR_SELECT_COLUMNS)} FROM errors"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY timestamp DESC, id DESC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    elif offset > 0:
        sql += " LIMIT -1 OFFSET ?"
        params.append(offset)
    return sql, params


def _loads_selectors_matched(value: str | None) -> dict[str, int] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring malformed selectors_matched JSON in error row: %s", exc)
        return None
    if not isinstance(parsed, dict):
        logger.warning("Ignoring malformed selectors_matched JSON in error row: expected object")
        return None

    selectors: dict[str, int] = {}
    for selector, count in parsed.items():
        if not isinstance(count, int) or isinstance(count, bool):
            logger.warning(
                "Ignoring malformed selectors_matched JSON in error row: expected integer counts"
            )
            return None
        selectors[str(selector)] = count
    return selectors


def _loads_budget_details(value: str | None) -> BudgetErrorDetails | None:
    if value is None:
        return None
    try:
        return BudgetErrorDetails.model_validate_json(value)
    except (TypeError, ValueError) as exc:
        logger.warning("Ignoring malformed budget details JSON in error row: %s", exc)
        return None


def _row_to_error(row: Mapping[str, object]) -> ErrorRecord:
    selectors = cast(str | None, row["selectors_matched"])
    timestamp = parse_dt(cast(str | None, row["timestamp"]))
    if timestamp is None:
        raise ValueError("Error row is missing timestamp")
    error_type = ErrorType(cast(str, row["error_type"]))
    return ErrorRecord(
        job_id=cast(str, row["job_id"]),
        run_id=cast(str, row["run_id"]),
        project=cast(str, row["project"]),
        target_url=cast(str, row["target_url"]),
        attempt=cast(int, row["attempt"]),
        timestamp=timestamp,
        error_type=error_type,
        http_status=cast(int | None, row["http_status"]),
        fetcher_used=cast(str, row["fetcher_used"]),
        error_message=cast(str | None, row["error_message"]),
        selectors_matched=(
            None if error_type is ErrorType.budget_exceeded else _loads_selectors_matched(selectors)
        ),
        budget=(
            _loads_budget_details(selectors) if error_type is ErrorType.budget_exceeded else None
        ),
        action_taken=ActionTaken(cast(str, row["action_taken"])),
        resolved=bool(row["resolved"]),
    )


class SQLiteErrorStore:
    """SQLite implementation of :class:`~scrapeyard.storage.protocols.ErrorStore`."""

    async def log_error(self, error: ErrorRecord) -> None:
        await self.log_errors([error])

    async def log_errors(self, errors: list[ErrorRecord]) -> None:
        if not errors:
            return

        rows = [
            (
                error.job_id,
                error.run_id,
                error.project,
                error.target_url,
                error.attempt,
                fmt_dt(error.timestamp),
                error.error_type.value,
                error.http_status,
                error.fetcher_used,
                error.error_message,
                (
                    error.budget.model_dump_json()
                    if error.budget is not None
                    else (
                        json.dumps(error.selectors_matched)
                        if error.selectors_matched is not None
                        else None
                    )
                ),
                error.action_taken.value,
                int(error.resolved),
            )
            for error in errors
        ]
        async with get_db("errors.db") as db, db_transaction(db):
            await db.executemany(
                """INSERT INTO errors
                       (job_id, run_id, project, target_url, attempt,
                        timestamp, error_type, http_status, fetcher_used,
                        error_message, selectors_matched, action_taken,
                        resolved)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )

    async def query_errors(
        self,
        filters: ErrorFilters,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ErrorRecord]:
        sql, params = _build_query_errors_query(filters, limit, offset)
        async with get_db("errors.db", readonly=True) as db:
            cursor = await db.execute(sql, params)
            rows = cast(list[Mapping[str, object]], await cursor.fetchall())
        return [_row_to_error(r) for r in rows]

    async def count_errors_for_run(self, run_id: str) -> int:
        """Return the number of error records for a given run_id."""
        async with get_db("errors.db", readonly=True) as db:
            cursor = await db.execute(
                "SELECT COUNT(*) AS error_count FROM errors WHERE run_id = ?",
                (run_id,),
            )
            row = await cursor.fetchone()
            return row["error_count"] if row else 0

    async def delete_errors_for_job(self, job_id: str) -> None:
        """Delete all error records for a job."""
        async with get_db("errors.db") as db, db_transaction(db):
            await db.execute("DELETE FROM errors WHERE job_id=?", (job_id,))

    @staticmethod
    async def _delete_error_batch(
        column: str,
        value: str,
        *,
        limit: int,
    ) -> tuple[int, bool]:
        if column not in {"job_id", "run_id"}:  # pragma: no cover - internal defense
            raise ValueError("Unsupported error retention key")
        if limit < 1:
            raise ValueError("Error cleanup limit must be positive")
        async with get_db("errors.db") as db, db_transaction(db, immediate=True):
            cursor = await db.execute(
                f"""DELETE FROM errors
                    WHERE id IN (
                        SELECT id FROM errors
                        WHERE {column} = ?
                        ORDER BY timestamp, id
                        LIMIT ?
                    )""",
                (value, limit),
            )
            deleted = cursor.rowcount
            if deleted < limit:
                return deleted, False
            remaining_cursor = await db.execute(
                f"SELECT 1 FROM errors WHERE {column} = ? LIMIT 1",
                (value,),
            )
            remaining = await remaining_cursor.fetchone() is not None
            return deleted, remaining

    async def delete_errors_for_job_batch(
        self,
        job_id: str,
        *,
        limit: int,
    ) -> tuple[int, bool]:
        return await self._delete_error_batch("job_id", job_id, limit=limit)

    async def delete_errors_for_run_batch(
        self,
        run_id: str,
        *,
        limit: int,
    ) -> tuple[int, bool]:
        return await self._delete_error_batch("run_id", run_id, limit=limit)

    async def delete_expired_errors(
        self,
        expired_before: datetime,
        *,
        limit: int,
    ) -> int:
        """Delete a deterministic bounded batch of aged error rows."""

        if limit < 1:
            raise ValueError("Error cleanup limit must be positive")
        async with get_db("errors.db") as db, db_transaction(db, immediate=True):
            cursor = await db.execute(
                """DELETE FROM errors
                   WHERE id IN (
                       SELECT id FROM errors
                       WHERE timestamp <= ?
                       ORDER BY timestamp, id
                       LIMIT ?
                   )""",
                (fmt_dt(expired_before), limit),
            )
            return cursor.rowcount

    async def summarize_cleanup_backlog(
        self,
        *,
        expired_before: datetime,
    ) -> dict[str, CleanupBacklogSnapshot]:
        """Return exact error-retention backlog using the delete predicate."""

        async with get_db("errors.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT COUNT(*) AS eligible_count,
                          MIN(timestamp) AS oldest_eligible_at
                   FROM errors
                   WHERE timestamp <= ?""",
                (fmt_dt(expired_before),),
            )
            row = await cursor.fetchone()
        assert row is not None
        return {
            "expired_errors": CleanupBacklogSnapshot(
                int(row["eligible_count"]),
                parse_dt(row["oldest_eligible_at"]),
            )
        }
