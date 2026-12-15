"""SQL column constants, typing base, and row-mapping helpers for SQLite job storage."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, cast

import aiosqlite

from scrapeyard.common.dt import parse_dt
from scrapeyard.models.job import Job, JobMetadata, JobRun, JobStatus, JobSummary
from scrapeyard.storage.secret_envelope import reveal_text

RowMapping = Mapping[str, object]

JOB_COLUMNS = (
    "job_id",
    "project",
    "name",
    "status",
    "config_yaml",
    "created_at",
    "updated_at",
    "schedule_cron",
    "schedule_timezone",
    "schedule_enabled",
    "current_run_id",
    "current_trigger",
    "deletion_requested_at",
    "delete_results_on_delete",
    "schedule_failure_at",
    "schedule_failure_code",
    "schedule_consecutive_failures",
)

# The columns GET /jobs lists. Leaving out config_yaml saves fetching and
# decrypting every row's whole config.
JOB_SUMMARY_COLUMNS = (
    "job_id",
    "project",
    "name",
    "status",
    "created_at",
    "updated_at",
    "schedule_cron",
    "schedule_timezone",
    "schedule_enabled",
    "schedule_failure_at",
    "schedule_failure_code",
    "schedule_consecutive_failures",
)

JOB_METADATA_COLUMNS = (
    "job_id",
    "project",
    "name",
    "status",
    "current_run_id",
    "schedule_cron",
    "schedule_timezone",
    "schedule_enabled",
    "schedule_failure_code",
    "updated_at",
    "config_hash",
)

JOB_RUN_COLUMNS = (
    "run_id",
    "job_id",
    "status",
    "trigger",
    "config_hash",
    "started_at",
    "heartbeat_at",
    "completed_at",
    "record_count",
    "error_count",
    "failure_code",
)


def select_columns(columns: tuple[str, ...], *, table_alias: str | None = None) -> str:
    prefix = "" if table_alias is None else f"{table_alias}."
    return ", ".join(f"{prefix}{column}" for column in columns)


class _JobStoreBase(ABC):
    """Shared mixin base declaring connection and crypto hooks on SQLiteJobStore."""

    @abstractmethod
    def _read_db(self) -> AbstractAsyncContextManager[aiosqlite.Connection]: ...

    @abstractmethod
    def _write_tx(
        self, *, immediate: bool = False
    ) -> AbstractAsyncContextManager[aiosqlite.Connection]: ...

    @staticmethod
    @abstractmethod
    def _reveal_verified(value: str, *, purpose: str, expected_hash: str) -> str | None: ...

    @staticmethod
    @abstractmethod
    def _reveal_verified_identity(
        value: str,
        *,
        purpose: str,
        expected_hash: str,
        cached_identity: tuple[object, object] | None,
    ) -> tuple[object, object] | None: ...


def _optional_row_value(row: RowMapping, key: str) -> object | None:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _job_summary_fields(row: RowMapping) -> dict[str, Any]:
    created_at = parse_dt(cast(str | None, row["created_at"]))
    if created_at is None:
        raise ValueError("Job row is missing created_at")
    return {
        "job_id": cast(str, row["job_id"]),
        "project": cast(str, row["project"]),
        "name": cast(str, row["name"]),
        "status": JobStatus(cast(str, row["status"])),
        "created_at": created_at,
        "updated_at": parse_dt(cast(str | None, row["updated_at"])),
        "schedule_cron": cast(str | None, row["schedule_cron"]),
        "schedule_timezone": cast(
            str,
            _optional_row_value(row, "schedule_timezone") or "UTC",
        ),
        "schedule_enabled": bool(row["schedule_enabled"]),
        "schedule_failure_at": parse_dt(
            cast(str | None, _optional_row_value(row, "schedule_failure_at"))
        ),
        "schedule_failure_code": cast(
            str | None,
            _optional_row_value(row, "schedule_failure_code"),
        ),
        "schedule_consecutive_failures": cast(
            int,
            _optional_row_value(row, "schedule_consecutive_failures") or 0,
        ),
    }


def row_to_job(row: RowMapping) -> Job:
    fields = _job_summary_fields(row)
    return Job(
        **fields,
        config_yaml=reveal_text(
            cast(str, row["config_yaml"]),
            purpose=f"jobs.config_yaml:{fields['job_id']}",
        ),
        current_run_id=cast(str | None, row["current_run_id"]),
        current_trigger=cast(
            str | None,
            _optional_row_value(row, "current_trigger"),
        ),
        deletion_requested_at=parse_dt(
            cast(str | None, _optional_row_value(row, "deletion_requested_at"))
        ),
        delete_results_on_delete=(
            None
            if _optional_row_value(row, "delete_results_on_delete") is None
            else bool(_optional_row_value(row, "delete_results_on_delete"))
        ),
    )


def row_to_job_metadata(row: RowMapping) -> JobMetadata:
    return JobMetadata(
        job_id=cast(str, row["job_id"]),
        project=cast(str, row["project"]),
        name=cast(str, row["name"]),
        status=JobStatus(cast(str, row["status"])),
        current_run_id=cast(str | None, row["current_run_id"]),
        schedule_cron=cast(str | None, row["schedule_cron"]),
        schedule_timezone=cast(
            str,
            _optional_row_value(row, "schedule_timezone") or "UTC",
        ),
        schedule_enabled=bool(row["schedule_enabled"]),
        schedule_failure_code=cast(
            str | None,
            _optional_row_value(row, "schedule_failure_code"),
        ),
        updated_at=parse_dt(cast(str | None, row["updated_at"])),
        config_hash=cast(str, _optional_row_value(row, "config_hash") or ""),
    )


def row_to_job_run(row: RowMapping) -> JobRun:
    started_at = parse_dt(cast(str | None, row["started_at"]))
    if started_at is None:
        raise ValueError("Job run row is missing started_at")
    heartbeat_at = parse_dt(cast(str | None, row["heartbeat_at"]))
    if heartbeat_at is None:
        raise ValueError("Job run row is missing heartbeat_at")
    return JobRun(
        run_id=cast(str, row["run_id"]),
        job_id=cast(str, row["job_id"]),
        status=JobStatus(cast(str, row["status"])),
        trigger=cast(str, row["trigger"]),
        config_hash=cast(str, row["config_hash"]),
        started_at=started_at,
        heartbeat_at=heartbeat_at,
        completed_at=parse_dt(cast(str | None, row["completed_at"])),
        record_count=cast(int | None, row["record_count"]),
        error_count=cast(int, row["error_count"]),
        failure_code=cast(str | None, _optional_row_value(row, "failure_code")),
    )


def row_to_job_with_stats(
    row: RowMapping,
) -> tuple[Job, int, datetime | None]:
    job = row_to_job(row)
    run_count = cast(int, row["run_count"])
    last_run_at = parse_dt(cast(str | None, row["last_run_at"]))
    return job, run_count, last_run_at


def row_to_job_summary_with_stats(
    row: RowMapping,
) -> tuple[JobSummary, int, datetime | None]:
    summary = JobSummary(**_job_summary_fields(row))
    run_count = cast(int, row["run_count"])
    last_run_at = parse_dt(cast(str | None, row["last_run_at"]))
    return summary, run_count, last_run_at


def row_to_project_summary(row: RowMapping) -> tuple[str, str, int]:
    return cast(str, row["project"]), cast(str, row["status"]), cast(int, row["count"])


def row_to_schedule_state(row: RowMapping) -> tuple[str, str, str, bool]:
    return (
        cast(str, row["job_id"]),
        cast(str, row["schedule_cron"]),
        cast(str, row["schedule_timezone"]),
        bool(row["schedule_enabled"]),
    )


PROJECT_SUMMARY_QUERY = (
    "SELECT project, status, COUNT(*) AS count FROM jobs GROUP BY project, status"
)

SCHEDULED_JOBS_QUERY = (
    "SELECT job_id, schedule_cron, schedule_timezone, schedule_enabled "
    "FROM jobs WHERE schedule_cron IS NOT NULL "
    "AND status NOT IN ('cancelled', 'deleting')"
)


def build_list_jobs_with_stats_query(
    project: str | None,
    limit: int | None,
    offset: int,
) -> tuple[str, list[object]]:
    job_cols = select_columns(JOB_SUMMARY_COLUMNS, table_alias="j")
    params: list[object] = []
    sql = (
        f"SELECT {job_cols}, "
        "j.lifetime_run_count AS run_count, "
        "j.last_run_at "
        "FROM jobs j"
    )
    if project is not None:
        sql += " WHERE j.project = ?"
        params.append(project)
    sql += (
        " ORDER BY COALESCE(j.last_run_at, j.updated_at, j.created_at) DESC, "
        "j.created_at DESC, j.job_id DESC"
    )
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    elif offset > 0:
        sql += " LIMIT -1 OFFSET ?"
        params.append(offset)
    return sql, params
