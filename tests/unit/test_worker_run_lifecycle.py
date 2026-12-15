"""Tests for worker run lifecycle: creation, finalization, crash, and supersession."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest

from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import ErrorType, Job
from scrapeyard.queue.run_lifecycle import build_run_paths, handle_crash
from scrapeyard.queue.worker import scrape_task
from scrapeyard.storage.database import close_db, init_db
from scrapeyard.storage.error_store import SQLiteErrorStore
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.types import RunOwnershipError
from tests.unit.worker_helpers import (
    SIMPLE_YAML,
    make_config_mock,
    make_job,
    make_settings_mock,
    run_scrape_task,
)


@pytest.fixture
async def db_dir(tmp_path: Path):
    path = tmp_path / "db"
    await init_db(str(path))
    try:
        yield path
    finally:
        await close_db()


async def _insert_job_row(db_dir: Path, job: Job, *, trigger: str = "adhoc") -> None:
    """Insert a job row into the real DB for tests using real SQLiteJobStore."""
    async with aiosqlite.connect(db_dir / "jobs.db") as db:
        await db.execute(
            """INSERT INTO jobs (job_id, project, name, status,
               config_yaml, config_hash, created_at, updated_at, schedule_cron,
               schedule_enabled, current_run_id, current_trigger)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job.job_id,
                job.project,
                job.name,
                job.status.value,
                job.config_yaml,
                hashlib.sha256(job.config_yaml.encode()).hexdigest(),
                job.created_at.isoformat() if job.created_at else None,
                job.updated_at.isoformat() if job.updated_at else None,
                job.schedule_cron,
                int(job.schedule_enabled),
                job.current_run_id,
                trigger if job.current_run_id else None,
            ),
        )
        await db.commit()


async def _run_sqlite_scrape(
    db_dir: Path,
    *,
    run_id: str,
    target_result: TargetResult,
    config_yaml: str = SIMPLE_YAML,
    trigger: str = "adhoc",
) -> AsyncMock:
    job = make_job(current_run_id=run_id, config_yaml=config_yaml)
    await _insert_job_row(db_dir, job, trigger=trigger)
    result_store = AsyncMock()
    with (
        patch("scrapeyard.queue.worker.load_config", return_value=make_config_mock()),
        patch("scrapeyard.queue.worker.scrape_target", return_value=target_result),
        patch(
            "scrapeyard.queue.worker.get_settings",
            return_value=make_settings_mock(adaptive_dir=str(db_dir.parent / "adaptive")),
        ),
    ):
        await scrape_task(
            "job-1",
            config_yaml,
            run_id=run_id,
            trigger=trigger,
            job_store=SQLiteJobStore(),
            result_store=result_store,
            error_store=SQLiteErrorStore(),
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )
    return result_store


class TestRunSuperseded:
    @pytest.mark.parametrize(
        ("current_run_id", "delivery_run_id", "should_claim"),
        [
            ("run-1", None, True),
            ("run-1", "run-1", True),
            ("run-1", "run-2", False),
            (None, "run-1", True),
        ],
        ids=["none_delivery_uses_current", "matching_ids", "differing_ids_superseded", "unassigned_queued"],
    )
    async def test_delivery_supersession_controls_claim(
        self, current_run_id, delivery_run_id, should_claim
    ):
        job_store = AsyncMock()
        job_store.get_job.return_value = make_job(current_run_id=current_run_id)
        job_store.queue_run.return_value = True
        job_store.claim_run.return_value = False

        await run_scrape_task(make_config_mock(), [], run_id=delivery_run_id, job_store=job_store)

        if should_claim:
            job_store.claim_run.assert_awaited_once()
        else:
            job_store.claim_run.assert_not_awaited()


@pytest.mark.parametrize("enabled", [False, True])
def test_build_run_paths(tmp_path: Path, enabled: bool):
    settings = SimpleNamespace(
        adaptive_dir=str(tmp_path / "adaptive"),
        storage_results_dir=str(tmp_path / "results"),
        browser_debug_enabled=enabled,
    )

    adaptive_dir, artifacts_dir = build_run_paths(settings, "proj", "job", "run-1")

    assert adaptive_dir == str(tmp_path / "adaptive" / "proj")
    expected_artifacts = (
        str(tmp_path / "results" / "proj" / "job" / "run-1" / "artifacts") if enabled else None
    )
    assert artifacts_dir == expected_artifacts


class TestRunCreationAndFinalization:
    async def test_successful_run_persists_job_runs_row_hash_and_counts(self, db_dir: Path):
        yaml_text = "project: test\nname: hash-check\ntarget:\n  url: http://x\n  selectors:\n    t: h1"
        expected_hash = hashlib.sha256(yaml_text.encode()).hexdigest()
        result_store = await _run_sqlite_scrape(
            db_dir,
            run_id="run-fin",
            config_yaml=yaml_text,
            trigger="scheduled",
            target_result=TargetResult(
                url="http://example.com",
                status="success",
                data=[{"title": "A"}, {"title": "B"}, {"title": "C"}],
            ),
        )

        async with aiosqlite.connect(db_dir / "jobs.db") as db:
            cursor = await db.execute(
                "SELECT run_id, job_id, status, trigger, config_hash, "
                "completed_at, record_count, error_count "
                "FROM job_runs WHERE run_id = ?",
                ("run-fin",),
            )
            row = await cursor.fetchone()

        assert row is not None
        run_id, job_id, status, trigger, config_hash, completed_at, record_count, error_count = row
        assert (run_id, job_id, status, trigger, config_hash) == (
            "run-fin",
            "job-1",
            "complete",
            "scheduled",
            expected_hash,
        )
        assert completed_at is not None
        assert (record_count, error_count) == (3, 0)
        stored = result_store.save_result.call_args.args[1]
        assert stored["run_id"] == "run-fin"
        assert stored["config_hash"] == expected_hash

    async def test_no_run_id_generates_claims_and_finalizes_owned_run(self):
        """A legacy delivery without run_id reserves, claims, and finalizes a generated ID."""
        outcome = await run_scrape_task(
            make_config_mock(),
            [TargetResult(url="http://example.com", status="success", data=[{"title": "A"}])],
            run_id=None,
        )

        outcome.job_store.queue_run.assert_awaited_once()
        generated_run_id = outcome.job_store.queue_run.await_args.kwargs["new_run_id"]
        assert generated_run_id
        assert outcome.job_store.claim_run.await_args.args[0] == generated_run_id
        assert outcome.job_store.finalize_owned_run.await_args.args[1] == generated_run_id

    async def test_finalization_counts_errors_from_error_db(self, db_dir: Path):
        """error_count in job_runs is queried from errors.db for the run_id."""
        async with aiosqlite.connect(db_dir / "errors.db") as db:
            for _ in range(3):
                await db.execute(
                    "INSERT INTO errors "
                    "(job_id, run_id, project, target_url, attempt, timestamp, "
                    "error_type, fetcher_used, action_taken, resolved) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "job-1",
                        "run-err",
                        "test",
                        "http://x",
                        1,
                        "2024-01-01T00:00:00",
                        "http_error",
                        "basic",
                        "fail",
                        0,
                    ),
                )
            await db.commit()

        await _run_sqlite_scrape(
            db_dir,
            run_id="run-err",
            target_result=TargetResult(
                url="http://example.com", status="success", data=[{"title": "A"}]
            ),
        )

        async with aiosqlite.connect(db_dir / "jobs.db") as db:
            row = await (
                await db.execute("SELECT error_count FROM job_runs WHERE run_id = ?", ("run-err",))
            ).fetchone()
        assert row is not None and row[0] == 3

    async def test_failed_run_finalized_with_failed_status(self, db_dir: Path):
        """When all targets fail, the run row should be updated to 'failed'."""
        await _run_sqlite_scrape(
            db_dir,
            run_id="run-fail",
            target_result=TargetResult(
                url="http://example.com",
                status="failed",
                data=[],
                errors=["timeout"],
                error_type=ErrorType.timeout,
            ),
        )

        async with aiosqlite.connect(db_dir / "jobs.db") as db:
            row = await (
                await db.execute(
                    "SELECT status, completed_at, record_count FROM job_runs WHERE run_id = ?",
                    ("run-fail",),
                )
            ).fetchone()
        assert row is not None
        status, completed_at, record_count = row
        assert status == "failed"
        assert completed_at is not None
        assert record_count == 0


class TestRunCrashHandling:
    async def test_crash_marks_run_failed(self, db_dir: Path):
        """On exception, run_id row is updated to status='failed' with completed_at."""
        job = make_job(current_run_id="run-crash")
        job_store = SQLiteJobStore()
        await _insert_job_row(db_dir, job)
        assert await job_store.claim_run(
            "run-crash",
            "job-1",
            "adhoc",
            hashlib.sha256(job.config_yaml.encode()).hexdigest(),
            job.created_at,
        )

        await handle_crash("job-1", "run-crash", job_store)

        async with aiosqlite.connect(db_dir / "jobs.db") as db:
            row = await (
                await db.execute(
                    "SELECT status, completed_at FROM job_runs WHERE run_id = ?", ("run-crash",)
                )
            ).fetchone()
        assert row is not None
        assert row[0] == "failed" and row[1] is not None

    async def test_crash_does_not_overwrite_already_finalized_run(self, db_dir: Path):
        """The AND status='running' guard prevents overwriting a completed run."""
        job = make_job(status="complete", current_run_id="run-no-overwrite")
        await _insert_job_row(db_dir, job)
        async with aiosqlite.connect(db_dir / "jobs.db") as db:
            await db.execute(
                "INSERT INTO job_runs "
                "(run_id, job_id, status, trigger, config_hash, started_at, heartbeat_at, "
                "completed_at, record_count, error_count) "
                "VALUES (?, ?, 'complete', 'adhoc', 'abc', "
                "'2024-01-01T00:00:00', '2024-01-01T00:00:30', '2024-01-01T00:01:00', 5, 0)",
                ("run-no-overwrite", "job-1"),
            )
            await db.commit()

        await handle_crash("job-1", "run-no-overwrite", SQLiteJobStore())

        async with aiosqlite.connect(db_dir / "jobs.db") as db:
            row = await (
                await db.execute(
                    "SELECT status, record_count FROM job_runs WHERE run_id = ?",
                    ("run-no-overwrite",),
                )
            ).fetchone()
        assert row == ("complete", 5)

    @pytest.mark.parametrize(
        ("run_id", "fail_side_effect", "expect_fail_call"),
        [
            (None, None, False),
            ("run-db-fail", RuntimeError("DB is dead"), True),
        ],
        ids=["no-run-id", "store-failure-swallowed"],
    )
    async def test_preclaim_crash_without_run_id_or_with_db_failure(
        self, run_id, fail_side_effect, expect_fail_call
    ):
        job_store = AsyncMock()
        job_store.get_job.return_value = make_job()
        if fail_side_effect is not None:
            job_store.fail_owned_run.side_effect = fail_side_effect

        with (
            patch("scrapeyard.queue.worker.load_config", side_effect=RuntimeError("boom")),
            patch("scrapeyard.queue.worker.get_settings", return_value=make_settings_mock()),
        ):
            await scrape_task(
                "job-1",
                SIMPLE_YAML,
                run_id=run_id,
                job_store=job_store,
                result_store=AsyncMock(),
                error_store=AsyncMock(),
                circuit_breaker=MagicMock(),
                rate_limiter=LocalDomainRateLimiter(),
            )

        if expect_fail_call:
            job_store.fail_owned_run.assert_awaited_once()
        else:
            job_store.fail_owned_run.assert_not_awaited()

    async def test_crash_handler_does_not_fail_superseded_job(self):
        job_store = AsyncMock()
        job_store.fail_owned_run.side_effect = RunOwnershipError("fail", "job-1", "old-run")

        await handle_crash("job-1", "old-run", job_store)

        job_store.fail_owned_run.assert_awaited_once()
        assert job_store.fail_owned_run.await_args.args[:2] == ("job-1", "old-run")


class TestErrorLoggingWithRunId:
    @pytest.mark.parametrize(
        ("delivery_run_id", "expected_run_id"),
        [("run-err-tag", "run-err-tag"), (None, "run-generated")],
        ids=["explicit-run-id", "generated-run-id"],
    )
    async def test_errors_tagged_with_owned_run_id(self, delivery_run_id, expected_run_id):
        fail_result = TargetResult(
            url="http://example.com",
            status="failed",
            data=[],
            errors=["connection refused"],
            error_type=ErrorType.network_error,
        )
        with patch("scrapeyard.queue.worker.generate_run_id", return_value="run-generated"):
            outcome = await run_scrape_task(
                make_config_mock(), [fail_result], run_id=delivery_run_id
            )

        logged_errors = outcome.error_store.log_errors.call_args.args[0]
        assert len(logged_errors) > 0
        for record in logged_errors:
            assert record.run_id == expected_run_id
            assert record.job_id == "job-1"
