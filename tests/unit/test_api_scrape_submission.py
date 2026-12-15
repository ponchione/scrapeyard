from __future__ import annotations

import asyncio
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest
from arq.jobs import ResultNotFound

from scrapeyard.api.scrape_submission import (
    submit_scrape_job,
    wait_for_persisted_job,
    wait_for_queued_job,
)
from scrapeyard.config.schema import ExecutionMode, FailStrategy, FetcherType
from scrapeyard.models.job import JobStatus
from scrapeyard.storage.job_store import DuplicateJobError


@dataclass
class _QueuedJob:
    should_timeout: bool = False

    async def result(self, timeout: float | None = None, *, poll_delay: float = 0.5) -> None:
        if self.should_timeout:
            raise TimeoutError


class _CancelledQueuedJob:
    async def result(self, timeout: float | None = None, *, poll_delay: float = 0.5) -> None:
        raise asyncio.CancelledError


class _BlockingQueuedJob:
    async def result(self, timeout: float | None = None, *, poll_delay: float = 0.5) -> None:
        await asyncio.Event().wait()


class _MissingQueuedJob:
    async def result(self, timeout: float | None = None, *, poll_delay: float = 0.5) -> None:
        raise ResultNotFound("obsolete delivery")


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
async def test_wait_for_queued_job_treats_arq_cancellation_as_terminal():
    completed = await wait_for_queued_job(
        _CancelledQueuedJob(),
        timeout_seconds=5,
        poll_delay_seconds=0.1,
    )

    assert completed is False


@pytest.mark.asyncio
async def test_wait_for_queued_job_treats_missing_delivery_as_non_authoritative():
    completed = await wait_for_queued_job(
        _MissingQueuedJob(),
        timeout_seconds=5,
        poll_delay_seconds=0.1,
    )

    assert completed is False


@pytest.mark.asyncio
async def test_wait_for_queued_job_propagates_request_cancellation():
    waiter = asyncio.create_task(
        wait_for_queued_job(
            _BlockingQueuedJob(),
            timeout_seconds=5,
            poll_delay_seconds=0.1,
        )
    )
    await asyncio.sleep(0)
    waiter.cancel()

    with pytest.raises(asyncio.CancelledError):
        await waiter


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [JobStatus.cancelled, JobStatus.deleting])
async def test_wait_for_persisted_job_stops_for_non_result_terminal_status(status):
    job_store = AsyncMock()
    job_store.get_job_metadata.return_value = MagicMock(status=status)

    completed = await wait_for_persisted_job(
        "job-1",
        job_store=job_store,
        timeout_seconds=5,
        poll_delay_seconds=0.1,
    )

    assert completed is False
    job_store.get_job_metadata.assert_awaited_once_with("job-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "should_timeout",
        "persisted_update",
        "sync_timeout_seconds",
        "sync_poll_delay_seconds",
        "expected_completed",
        "expected_status",
        "check_saved_run_id",
    ),
    [
        pytest.param(
            False,
            {"status": JobStatus.complete},
            5,
            0.1,
            True,
            "complete",
            False,
            id="sync-completion",
        ),
        pytest.param(
            False,
            {"status": JobStatus.queued},
            5,
            0.1,
            False,
            "queued",
            True,
            id="handler-return-active-queued",
        ),
        pytest.param(
            False,
            {"status": JobStatus.running},
            5,
            0.1,
            False,
            "running",
            True,
            id="handler-return-active-running",
        ),
        pytest.param(
            False,
            {"status": JobStatus.running, "current_run_id": "replacement-run"},
            5,
            0.1,
            False,
            "running",
            True,
            id="handler-return-replacement-run",
        ),
        pytest.param(
            True,
            {},
            0,
            0.25,
            False,
            "queued",
            True,
            id="sync-timeout-queued",
        ),
        pytest.param(
            True,
            {"status": JobStatus.running},
            0,
            0.25,
            False,
            "running",
            False,
            id="sync-timeout-running",
        ),
    ],
)
async def test_submit_scrape_job_sync_outcomes(
    should_timeout,
    persisted_update,
    sync_timeout_seconds,
    sync_poll_delay_seconds,
    expected_completed,
    expected_status,
    check_saved_run_id,
):
    job_store = AsyncMock()
    worker_pool = AsyncMock()
    saved_job = None

    async def _save_job(job):
        nonlocal saved_job
        saved_job = job

    async def _get_job_metadata(_job_id: str):
        assert saved_job is not None
        return saved_job.model_copy(update=persisted_update) if persisted_update else saved_job

    job_store.save_job.side_effect = _save_job
    job_store.get_job_metadata.side_effect = _get_job_metadata
    job_store.get_job_run.return_value = None
    worker_pool.enqueue.return_value = _QueuedJob(should_timeout=should_timeout)

    submission = await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.sync),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=sync_timeout_seconds,
        sync_poll_delay_seconds=sync_poll_delay_seconds,
    )

    assert submission.completed is expected_completed
    assert submission.status == expected_status
    if check_saved_run_id:
        assert saved_job is not None
        assert submission.run_id == saved_job.current_run_id


@pytest.mark.asyncio
async def test_submit_scrape_job_prefers_async_response_for_non_basic_targets():
    job_store = AsyncMock()
    worker_pool = AsyncMock()
    worker_pool.enqueue.return_value = _QueuedJob()

    submission = await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.auto, fetcher=FetcherType.dynamic),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=5,
        sync_poll_delay_seconds=0.1,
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
    worker_pool.enqueue.return_value = _QueuedJob()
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
    worker_pool.enqueue.return_value = _QueuedJob()

    await submit_scrape_job(
        config_yaml="project: integ",
        config=_config(ExecutionMode.async_, name="x" * 255),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=5,
        sync_poll_delay_seconds=0.1,
    )

    saved_job = job_store.save_job.call_args.args[0]
    assert len(saved_job.name.encode("utf-8")) <= 255
    assert saved_job.name.startswith("x" * 246)
    assert saved_job.name[246] == "-"
