from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from scrapeyard.api.scrape_submission import (
    submit_scrape_job,
    wait_for_terminal_status,
)
from scrapeyard.config.schema import ExecutionMode, FailStrategy, FetcherType
from scrapeyard.models.job import JobStatus
from scrapeyard.storage.job_store import DuplicateJobError


def _config(
    mode: ExecutionMode,
    fetcher: FetcherType = FetcherType.basic,
    with_pagination: bool = False,
    *,
    name: str = "route-cleanup",
):
    target = MagicMock(fetcher=fetcher, pagination=MagicMock() if with_pagination else None)
    execution = MagicMock(mode=mode, priority=MagicMock(value="normal"))
    execution.fail_strategy = FailStrategy.partial
    config = MagicMock(
        project="integ",
        execution=execution,
        resolved_targets=MagicMock(return_value=[target]),
    )
    config.name = name
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [JobStatus.cancelled, JobStatus.deleting])
async def test_wait_stops_for_non_result_terminal_status(status):
    job_store = AsyncMock()
    job_store.get_job_metadata.return_value = MagicMock(status=status)

    ended = await wait_for_terminal_status(
        "job-1",
        job_store=job_store,
        timeout_seconds=5,
        poll_delay_seconds=0.1,
    )

    assert ended is status
    job_store.get_job_metadata.assert_awaited_once_with("job-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "expected_status", "expected_completed"),
    [
        pytest.param([JobStatus.complete], "complete", True, id="complete"),
        pytest.param(
            [JobStatus.queued, JobStatus.running, JobStatus.failed], "failed", True, id="failed"
        ),
        pytest.param([JobStatus.running], "running", False, id="timeout-running"),
        pytest.param([JobStatus.queued], "queued", False, id="timeout-queued"),
        pytest.param([JobStatus.queued, JobStatus.cancelled], "cancelled", False, id="cancelled"),
    ],
)
async def test_submit_scrape_job_sync_outcomes(statuses, expected_status, expected_completed):
    job_store = AsyncMock()
    seen = iter(statuses)
    status = None

    async def _get_job_metadata(_job_id: str):
        nonlocal status
        status = next(seen, status)
        return MagicMock(status=status)

    job_store.get_job_metadata.side_effect = _get_job_metadata

    submission = await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.sync),
        job_store=job_store,
        worker_pool=AsyncMock(),
        sync_timeout_seconds=0.05,
        sync_poll_delay_seconds=0.001,
        config_hash="hash",
    )

    assert submission.status == expected_status
    assert submission.completed is expected_completed
    assert submission.run_id == job_store.save_job.await_args.args[0].current_run_id


@pytest.mark.asyncio
async def test_submit_scrape_job_prefers_async_response_for_non_basic_targets():
    job_store = AsyncMock()
    worker_pool = AsyncMock()

    submission = await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.auto, fetcher=FetcherType.dynamic),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=5,
        sync_poll_delay_seconds=0.1,
        config_hash="hash",
    )

    assert submission.completed is False
    assert submission.status == "queued"


@pytest.mark.asyncio
async def test_submit_scrape_job_removes_job_when_enqueue_fails():
    job_store = AsyncMock()
    worker_pool = AsyncMock()
    worker_pool.enqueue.side_effect = RuntimeError("redis unavailable")

    with pytest.raises(RuntimeError, match="redis unavailable"):
        await submit_scrape_job(
            config_yaml="project: integ",
            config=_config(ExecutionMode.async_),
            job_store=job_store,
                worker_pool=worker_pool,
            sync_timeout_seconds=5,
            sync_poll_delay_seconds=0.1,
            config_hash="hash",
        )

    saved_job = job_store.save_job.call_args.args[0]
    job_store.rollback_queued_submission.assert_awaited_once_with(
        saved_job.job_id,
        saved_job.current_run_id,
    )


@pytest.mark.asyncio
async def test_submit_scrape_job_retries_ad_hoc_name_collision(monkeypatch):
    job_store = AsyncMock()
    worker_pool = AsyncMock()
    generated_names = iter(["duplicate", "unique"])

    async def _save_job(job):
        if job.name == "duplicate":
            raise DuplicateJobError(job.project, job.name)

    monkeypatch.setattr(
        "scrapeyard.api.scrape_submission._adhoc_job_name",
        lambda _config_name: next(generated_names),
    )
    job_store.save_job.side_effect = _save_job

    submission = await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.async_),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=5,
        sync_poll_delay_seconds=0.1,
        config_hash="hash",
    )

    saved_jobs = [call.args[0] for call in job_store.save_job.await_args_list]
    assert [job.name for job in saved_jobs] == ["duplicate", "unique"]
    assert submission.job_id == saved_jobs[1].job_id
    worker_pool.enqueue.assert_awaited_once()
    assert worker_pool.enqueue.await_args.args[0] == saved_jobs[1].job_id


@pytest.mark.asyncio
async def test_submit_scrape_job_keeps_generated_name_within_path_limit():
    job_store = AsyncMock()
    worker_pool = AsyncMock()

    await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.async_, name="x" * 255),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=5,
        sync_poll_delay_seconds=0.1,
        config_hash="hash",
    )

    saved_job = job_store.save_job.call_args.args[0]
    assert len(saved_job.name.encode("utf-8")) <= 255
    assert saved_job.name.startswith("x" * 246)
    assert saved_job.name[246] == "-"
