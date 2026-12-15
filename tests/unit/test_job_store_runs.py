"""Tests for SQLiteJobStore run-related query methods."""

from __future__ import annotations

from datetime import datetime

import pytest

from scrapeyard.models.job import JobRun, JobStatus, JobSummary
from scrapeyard.storage.database import get_db
from scrapeyard.storage.secret_envelope import SecretDecryptionError
from tests.factories import make_job_model


async def _insert_run(
    run_id: str,
    job_id: str,
    status: str,
    trigger: str,
    config_hash: str,
    started_at: str,
    completed_at: str | None = None,
    record_count: int | None = None,
    error_count: int = 0,
    heartbeat_at: str | None = None,
) -> None:
    heartbeat_at = heartbeat_at or started_at
    async with get_db("jobs.db") as db:
        await db.execute(
            "INSERT INTO job_runs "
            "(run_id, job_id, status, trigger, config_hash, "
            "started_at, heartbeat_at, completed_at, record_count, error_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                job_id,
                status,
                trigger,
                config_hash,
                started_at,
                heartbeat_at,
                completed_at,
                record_count,
                error_count,
            ),
        )
        await db.commit()


# ---------------------------------------------------------------------------
# get_job_runs
# ---------------------------------------------------------------------------


async def test_get_job_runs_empty_and_scoped_to_target_job(store):
    await store.save_job(make_job_model(job_id="j-1", project="acme", name="a"))
    await store.save_job(make_job_model(job_id="j-2", project="acme", name="b"))
    assert await store.get_job_runs("j-1") == []

    await _insert_run(
        "r-1",
        "j-1",
        "complete",
        "adhoc",
        "abc123",
        "2026-03-10T09:00:00",
        "2026-03-10T09:05:00",
        42,
        3,
    )
    await _insert_run("r-2", "j-2", "complete", "adhoc", "bbb", "2026-03-10T11:00:00")

    runs = await store.get_job_runs("j-1")
    assert len(runs) == 1
    run = runs[0]
    assert isinstance(run, JobRun)
    assert run.run_id == "r-1"
    assert run.job_id == "j-1"
    assert run.status == JobStatus.complete
    assert run.trigger == "adhoc"
    assert run.config_hash == "abc123"
    assert run.started_at == datetime(2026, 3, 10, 9, 0, 0)
    assert run.completed_at == datetime(2026, 3, 10, 9, 5, 0)
    assert run.record_count == 42
    assert run.error_count == 3


async def test_get_job_runs_orders_newest_first_and_respects_limit(store):
    await store.save_job(make_job_model(job_id="j-1", project="acme", name="a"))

    for i in range(5):
        await _insert_run(
            f"r-{i}",
            "j-1",
            "complete",
            "scheduled",
            "aaa",
            f"2026-03-01T{10 + i:02d}:00:00",
        )

    all_runs = await store.get_job_runs("j-1")
    assert [r.run_id for r in all_runs] == ["r-4", "r-3", "r-2", "r-1", "r-0"]

    limited = await store.get_job_runs("j-1", limit=2)
    assert [r.run_id for r in limited] == ["r-4", "r-3"]


# ---------------------------------------------------------------------------
# get_job_with_stats, get_job_project, and list_jobs_with_stats
# ---------------------------------------------------------------------------


async def test_get_job_with_stats_returns_job_count_and_last_run(store):
    await store.save_job(make_job_model(job_id="j-1", project="acme", name="a"))
    assert await store.get_job_with_stats("j-1") == (await store.get_job("j-1"), 0, None)

    await store.save_job(make_job_model(job_id="j-2", project="acme", name="b"))
    await _insert_run("r-1", "j-1", "complete", "adhoc", "aaa", "2026-03-01T10:00:00")
    await _insert_run("r-2", "j-1", "failed", "adhoc", "aaa", "2026-03-04T10:00:00")
    await _insert_run("r-3", "j-2", "complete", "adhoc", "bbb", "2026-03-05T10:00:00")

    assert await store.get_job_with_stats("j-1") == (
        await store.get_job("j-1"),
        2,
        datetime(2026, 3, 4, 10, 0, 0),
    )


async def test_get_job_with_stats_and_project_reject_unknown_jobs(store):
    with pytest.raises(KeyError):
        await store.get_job_with_stats("missing")
    with pytest.raises(KeyError):
        await store.get_job_project("missing")


async def test_project_and_summary_queries_do_not_decrypt_configs(store):
    await store.save_job(make_job_model(job_id="j-1", project="acme", name="a"))
    async with get_db("jobs.db") as db:
        await db.execute("UPDATE jobs SET config_yaml = 'syenc:v1:test-v1:AAAA'")
        await db.commit()

    assert await store.get_job_project("j-1") == "acme"
    [(summary, run_count, last_run_at)] = await store.list_jobs_with_stats()
    assert summary.job_id == "j-1"
    assert (run_count, last_run_at) == (0, None)
    with pytest.raises(SecretDecryptionError):
        await store.get_job("j-1")


async def test_list_jobs_with_stats_filters_projects_and_aggregates_runs(store):
    await store.save_job(make_job_model(job_id="j-1", project="acme", name="a"))
    await store.save_job(make_job_model(job_id="j-2", project="acme", name="b"))
    await store.save_job(make_job_model(job_id="j-3", project="other", name="c"))

    await _insert_run("r-1", "j-1", "complete", "adhoc", "aaa", "2026-03-01T10:00:00")
    await _insert_run("r-2", "j-1", "complete", "adhoc", "aaa", "2026-03-05T15:00:00")
    await _insert_run("r-3", "j-3", "complete", "adhoc", "bbb", "2026-03-03T12:00:00")

    all_results = await store.list_jobs_with_stats()
    assert all(isinstance(job, JobSummary) for job, _, _ in all_results)
    by_id = {job.job_id: (count, last) for job, count, last in all_results}
    assert by_id == {
        "j-1": (2, datetime(2026, 3, 5, 15, 0, 0)),
        "j-2": (0, None),
        "j-3": (1, datetime(2026, 3, 3, 12, 0, 0)),
    }

    acme_results = await store.list_jobs_with_stats(project="acme")
    assert {job.job_id for job, _, _ in acme_results} == {"j-1", "j-2"}


async def test_list_jobs_with_stats_orders_by_latest_activity_and_paginates(store):
    await store.save_job(
        make_job_model(
            job_id="j-1",
            project="acme",
            name="run-newest",
            created_at=datetime(2026, 3, 1, 8, 0, 0),
        )
    )
    await store.save_job(
        make_job_model(
            job_id="j-2",
            project="acme",
            name="updated-no-run",
            created_at=datetime(2026, 3, 1, 7, 0, 0),
            updated_at=datetime(2026, 3, 5, 9, 0, 0),
        )
    )
    await store.save_job(
        make_job_model(
            job_id="j-3",
            project="acme",
            name="run-older",
            created_at=datetime(2026, 3, 1, 6, 0, 0),
        )
    )
    await store.save_job(
        make_job_model(
            job_id="j-4",
            project="acme",
            name="oldest",
            created_at=datetime(2026, 3, 1, 5, 0, 0),
        )
    )

    await _insert_run("r-1", "j-1", "complete", "adhoc", "aaa", "2026-03-06T12:00:00")
    await _insert_run("r-2", "j-3", "complete", "adhoc", "bbb", "2026-03-04T12:00:00")

    ordered = await store.list_jobs_with_stats()
    assert [job.job_id for job, _, _ in ordered] == ["j-1", "j-2", "j-3", "j-4"]

    paged = await store.list_jobs_with_stats(limit=2, offset=1)
    assert [job.job_id for job, _, _ in paged] == ["j-2", "j-3"]

    offset_only = await store.list_jobs_with_stats(limit=None, offset=2)
    assert [job.job_id for job, _, _ in offset_only] == ["j-3", "j-4"]


# ---------------------------------------------------------------------------
# recover_stale_running_jobs
# ---------------------------------------------------------------------------


async def test_recover_stale_running_jobs_fails_stale_run_and_matching_job(store):
    cutoff = datetime(2026, 3, 10, 12, 0, 0)
    recovered_at = datetime(2026, 3, 10, 12, 5, 0)
    await store.save_job(
        make_job_model(
            job_id="j-stale",
            project="acme",
            name="stale",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 10, 0, 0),
            current_run_id="r-stale",
        )
    )
    await store.save_job(
        make_job_model(
            job_id="j-fresh",
            project="acme",
            name="fresh",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 12, 30, 0),
            current_run_id="r-fresh",
        )
    )
    await _insert_run("r-stale", "j-stale", "running", "scheduled", "aaa", "2026-03-10T10:00:00")
    await _insert_run("r-fresh", "j-fresh", "running", "scheduled", "bbb", "2026-03-10T12:30:00")

    recovered = await store.recover_stale_running_jobs(cutoff, recovered_at)

    assert [item.job_id for item in recovered] == ["j-stale"]
    stale_job = await store.get_job("j-stale")
    fresh_job = await store.get_job("j-fresh")
    assert stale_job.status == JobStatus.failed
    assert stale_job.updated_at == recovered_at
    assert stale_job.current_run_id == "r-stale"
    assert fresh_job.status == JobStatus.running

    stale_run = (await store.get_job_runs("j-stale"))[0]
    fresh_run = (await store.get_job_runs("j-fresh"))[0]
    assert stale_run.status == JobStatus.failed
    assert stale_run.completed_at == recovered_at
    assert fresh_run.status == JobStatus.running


async def test_recover_stale_running_jobs_applies_deterministic_batch_limit(store):
    cutoff = datetime(2026, 3, 10, 12, 0, 0)
    recovered_at = datetime(2026, 3, 10, 12, 5, 0)
    for index in range(3):
        job_id = f"j-stale-{index}"
        run_id = f"r-stale-{index}"
        heartbeat = f"2026-03-10T{index + 8:02d}:00:00"
        await store.save_job(
            make_job_model(
                job_id=job_id,
                project="acme",
                name=job_id,
                status=JobStatus.running,
                updated_at=datetime(2026, 3, 10, index + 8, 0, 0),
                current_run_id=run_id,
            )
        )
        await _insert_run(
            run_id,
            job_id,
            "running",
            "adhoc",
            f"hash-{index}",
            heartbeat,
            heartbeat_at=heartbeat,
        )

    first = await store.recover_stale_running_jobs(cutoff, recovered_at, limit=2)
    second = await store.recover_stale_running_jobs(cutoff, recovered_at, limit=2)

    assert [item.job_id for item in first] == ["j-stale-0", "j-stale-1"]
    assert [item.job_id for item in second] == ["j-stale-2"]


async def test_recovery_uses_run_heartbeat_not_parent_job_timestamp(store):
    cutoff = datetime(2026, 3, 10, 12, 0, 0)
    recovered_at = datetime(2026, 3, 10, 12, 5, 0)
    await store.save_job(
        make_job_model(
            job_id="j-fresh-heartbeat",
            project="acme",
            name="fresh-heartbeat",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 10, 0, 0),
            current_run_id="r-fresh-heartbeat",
        )
    )
    await store.save_job(
        make_job_model(
            job_id="j-stale-heartbeat",
            project="acme",
            name="stale-heartbeat",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 12, 30, 0),
            current_run_id="r-stale-heartbeat",
        )
    )
    await _insert_run(
        "r-fresh-heartbeat",
        "j-fresh-heartbeat",
        "running",
        "scheduled",
        "aaa",
        "2026-03-10T10:00:00",
        heartbeat_at="2026-03-10T12:01:00",
    )
    await _insert_run(
        "r-stale-heartbeat",
        "j-stale-heartbeat",
        "running",
        "scheduled",
        "bbb",
        "2026-03-10T11:00:00",
        heartbeat_at="2026-03-10T11:59:00",
    )

    recovered = await store.recover_stale_running_jobs(cutoff, recovered_at)

    assert [item.job_id for item in recovered] == ["j-stale-heartbeat"]
    assert (await store.get_job("j-fresh-heartbeat")).status == JobStatus.running
    assert (await store.get_job("j-stale-heartbeat")).status == JobStatus.failed


async def test_recover_stale_running_jobs_fails_running_job_without_matching_run(store):
    cutoff = datetime(2026, 3, 10, 12, 0, 0)
    recovered_at = datetime(2026, 3, 10, 12, 5, 0)
    await store.save_job(
        make_job_model(
            job_id="j-missing-run",
            project="acme",
            name="missing-run",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 10, 0, 0),
            current_run_id="r-never-created",
        )
    )
    await store.save_job(
        make_job_model(
            job_id="j-recent-missing-run",
            project="acme",
            name="recent-missing-run",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 12, 30, 0),
            current_run_id="r-not-stale-yet",
        )
    )

    recovered = await store.recover_stale_running_jobs(cutoff, recovered_at)

    assert {item.job_id for item in recovered} == {
        "j-missing-run",
        "j-recent-missing-run",
    }
    stale_job = await store.get_job("j-missing-run")
    recent_job = await store.get_job("j-recent-missing-run")
    assert stale_job.status == JobStatus.failed
    assert stale_job.updated_at == recovered_at
    assert recent_job.status == JobStatus.failed


async def test_recover_stale_running_jobs_uses_terminal_run_status(store):
    cutoff = datetime(2026, 3, 10, 12, 0, 0)
    recovered_at = datetime(2026, 3, 10, 12, 5, 0)
    await store.save_job(
        make_job_model(
            job_id="j-finalized",
            project="acme",
            name="finalized",
            status=JobStatus.running,
            updated_at=datetime(2026, 3, 10, 10, 0, 0),
            current_run_id="r-finalized",
        )
    )
    await _insert_run(
        "r-finalized",
        "j-finalized",
        "partial",
        "scheduled",
        "ccc",
        "2026-03-10T10:00:00",
    )

    recovered = await store.recover_stale_running_jobs(cutoff, recovered_at)

    assert [item.job_id for item in recovered] == ["j-finalized"]
    job = await store.get_job("j-finalized")
    assert job.status == JobStatus.partial
    assert job.updated_at == recovered_at
