"""Tests for SQLiteJobStore CRUD operations."""

from __future__ import annotations

import pytest

from scrapeyard.models.job import JobStatus
from scrapeyard.storage.database import get_db
from scrapeyard.storage.job_rows import build_list_jobs_with_stats_query
from scrapeyard.storage.job_store import (
    DuplicateJobError,
    is_duplicate_job_integrity_error,
)
from tests.factories import make_job_model


def test_is_duplicate_job_integrity_error_matches_sqlite_unique_constraint() -> None:
    assert is_duplicate_job_integrity_error(
        "UNIQUE constraint failed: jobs.project, jobs.name"
    )
    assert is_duplicate_job_integrity_error(
        "sqlite3.IntegrityError: jobs.project, jobs.name"
    )
    assert not is_duplicate_job_integrity_error(
        "UNIQUE constraint failed: jobs.job_id"
    )


async def test_save_job_duplicate_name_raises_duplicate_job_error(store):
    await store.save_job(make_job_model(job_id="j-1", project="acme", name="shared"))

    with pytest.raises(DuplicateJobError, match="already exists") as exc_info:
        await store.save_job(make_job_model(job_id="j-2", project="acme", name="shared"))

    assert exc_info.value.project == "acme"
    assert exc_info.value.name == "shared"


async def test_save_and_get(store):
    job = make_job_model(
        job_id="j-1",
        project="acme",
        name="scrape-prices",
        config_yaml="target: https://example.com",
    )
    assert await store.save_job(job) == "j-1"

    fetched = await store.get_job("j-1")
    assert fetched.job_id == "j-1"
    assert fetched.project == "acme"
    assert fetched.name == "scrape-prices"
    assert fetched.status == JobStatus.queued
    assert fetched.schedule_enabled is True
    assert fetched.current_run_id is None


async def test_get_not_found(store):
    with pytest.raises(KeyError, match="Job not found"):
        await store.get_job("no-such-id")


async def test_rollback_queued_submission(store):
    await store.save_job(make_job_model(job_id="j-1", current_run_id="run-1"))
    assert await store.rollback_queued_submission("j-1", "run-1") is True
    assert await store.rollback_queued_submission("no-such-id", "run-1") is False

    with pytest.raises(KeyError):
        await store.get_job("j-1")


async def test_result_run_active_lookup_protects_exact_queued_or_running_owner(store):
    await store.save_job(
        make_job_model(
            job_id="j-1",
            project="acme",
            name="scrape-prices",
            current_run_id="run-queued",
        )
    )

    assert await store.result_run_is_active("acme", "scrape-prices", "run-queued")
    assert not await store.result_run_is_active("acme", "scrape-prices", "other")
    assert not await store.result_run_is_active("other", "scrape-prices", "run-queued")

    async with get_db("jobs.db") as db:
        await db.execute("UPDATE jobs SET status = 'complete' WHERE job_id = 'j-1'")
        await db.commit()
    assert not await store.result_run_is_active(
        "acme", "scrape-prices", "run-queued"
    )


async def test_project_stats_query_uses_summary_without_scanning_runs(store):
    sql, params = build_list_jobs_with_stats_query("acme", limit=10, offset=0)

    async with get_db("jobs.db") as db:
        cursor = await db.execute(f"EXPLAIN QUERY PLAN {sql}", params)
        plan = " ".join(str(row[3]) for row in await cursor.fetchall())

    assert "sqlite_autoindex_jobs_2" in plan
    assert "job_runs" not in sql


@pytest.mark.parametrize(
    ("project", "limit", "offset", "expected_clause", "expected_params"),
    [
        ("", 5, 0, "WHERE j.project = ?", ["", 5, 0]),
        (None, None, 3, "LIMIT -1 OFFSET ?", [3]),
    ],
)
def test_build_list_jobs_with_stats_query_edge_cases(
    project: str | None,
    limit: int | None,
    offset: int,
    expected_clause: str,
    expected_params: list[object],
) -> None:
    sql, params = build_list_jobs_with_stats_query(
        project=project,
        limit=limit,
        offset=offset,
    )

    assert expected_clause in sql
    assert "job_runs" not in sql
    assert params == expected_params


async def test_save_and_get_preserves_disabled_schedule(store):
    job = make_job_model(job_id="j-1", schedule_cron="*/5 * * * *", schedule_enabled=False)
    await store.save_job(job)

    fetched = await store.get_job("j-1")
    assert fetched.schedule_cron == "*/5 * * * *"
    assert fetched.schedule_enabled is False
