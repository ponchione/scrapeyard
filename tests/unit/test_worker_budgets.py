from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scrapeyard.common.budgets import RunBudget
from scrapeyard.common.settings import ServiceSettings
from scrapeyard.config.schema import ExecutionConfig, FailStrategy
from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import ErrorType, JobStatus
from scrapeyard.queue.browser_limiter import BrowserExecutionLimiter
from scrapeyard.queue.cancellation import RunActivityGuard
from scrapeyard.queue.worker import scrape_task
from scrapeyard.storage.database import init_db
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.types import SaveResultMeta
from tests.unit.worker_helpers import make_job


def _settings(tmp_path, **overrides) -> ServiceSettings:
    values = {
        "db_dir": str(tmp_path / "db"),
        "storage_results_dir": str(tmp_path / "results"),
        "adaptive_dir": str(tmp_path / "adaptive"),
        "log_dir": str(tmp_path / "logs"),
        "run_max_duration_seconds": 60,
        "run_max_fetched_bytes": 1000,
        "run_max_extracted_records": 3,
        "run_max_serialized_result_bytes": 4096,
        "run_max_browser_debug_bytes": 1000,
    }
    values.update(overrides)
    return ServiceSettings(**values)


def _stores(run_id: str):
    job = make_job(
        job_id="job-budget",
        name="budget-job",
        status=JobStatus.queued,
        current_run_id=run_id,
    )
    job_store = AsyncMock()
    job_store.get_job.return_value = job
    job_store.claim_run.return_value = True
    result_store = AsyncMock()
    result_store.save_result.return_value = SaveResultMeta(
        run_id=run_id,
        file_path="/tmp/result",
        record_count=0,
        serialized_bytes=256,
    )
    error_store = AsyncMock()
    error_store.count_errors_for_run.return_value = 1
    return job_store, result_store, error_store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_strategy",
    [FailStrategy.partial, FailStrategy.continue_, FailStrategy.all_or_nothing],
)
async def test_concurrent_targets_share_one_record_ceiling_and_always_fail(
    tmp_path,
    fail_strategy,
):
    run_id = "run-record-budget"
    job_store, result_store, error_store = _stores(run_id)
    config = f"""
project: test
name: budget-job
targets:
  - url: https://one.example.com
    selectors:
      title: h1
  - url: https://two.example.com
    selectors:
      title: h1
execution:
  concurrency: 2
  delay_between: 0
  fail_strategy: {fail_strategy.value}
webhook:
  url: https://hooks.example.com/budget
  on: [failed]
"""

    async def consume_two(target, *_args, budget, **_kwargs):
        budget.reserve_extracted_records(2)
        return TargetResult(
            url=target.url,
            status="success",
            data=[{"n": 1}, {"n": 2}],
            pages_scraped=1,
        )

    with patch("scrapeyard.queue.worker.scrape_target", consume_two), patch(
        "scrapeyard.queue.worker.get_settings",
        return_value=_settings(tmp_path),
    ):
        await scrape_task(
            "job-budget",
            config,
            run_id=run_id,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )

    budget_error = error_store.log_error.await_args.args[0]
    assert budget_error.error_type is ErrorType.budget_exceeded
    assert budget_error.budget.limit_name == "extracted_records"
    assert budget_error.budget.configured_limit == 3
    assert budget_error.budget.observed_amount == 4
    terminal_data = result_store.save_result.await_args.args[1]
    assert terminal_data["status"] == "failed"
    assert terminal_data["results"] == {}
    assert terminal_data["run_id"] == run_id
    assert terminal_data["config_hash"] == hashlib.sha256(config.encode()).hexdigest()
    delivery = job_store.finalize_owned_run.await_args.kwargs["webhook_delivery"]
    assert delivery.payload["config_hash"] == terminal_data["config_hash"]
    finalization = job_store.finalize_owned_run.await_args.args
    assert finalization[:5] == (
        "job-budget",
        run_id,
        JobStatus.failed.value,
        0,
        1,
    )
    intent = job_store.finalize_owned_run.await_args.kwargs["webhook_delivery"]
    assert intent is not None
    assert intent.event == "job.failed"
    assert intent.payload["delivery_id"] == intent.delivery_id


@pytest.mark.asyncio
async def test_estimated_result_growth_fails_before_persisting_oversized_artifact(
    tmp_path,
):
    run_id = "run-result-byte-budget"
    job_store, result_store, error_store = _stores(run_id)
    config = """
project: test
name: budget-job
target:
  url: https://one.example.com
  selectors:
    title: h1
"""

    async def exceed_result_budget(target, *_args, budget, **_kwargs):
        budget.reserve_estimated_result_bytes(4_000)
        budget.reserve_estimated_result_bytes(200)
        raise AssertionError("unreachable")

    with patch("scrapeyard.queue.worker.scrape_target", exceed_result_budget), patch(
        "scrapeyard.queue.worker.get_settings",
        return_value=_settings(tmp_path, run_max_serialized_result_bytes=4096),
    ):
        await scrape_task(
            "job-budget",
            config,
            run_id=run_id,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )

    budget_error = error_store.log_error.await_args.args[0]
    assert budget_error.error_type is ErrorType.budget_exceeded
    assert budget_error.budget.limit_name == "serialized_result_bytes"
    result_store.save_result.assert_awaited_once()
    terminal_data = result_store.save_result.await_args.args[1]
    assert terminal_data["status"] == "failed"
    assert terminal_data["results"] == {}
    assert result_store.save_result.await_args.kwargs["record_count"] == 0


@pytest.mark.asyncio
async def test_deadline_cancels_browser_targets_and_releases_permit(tmp_path):
    run_id = "run-deadline"
    job_store, result_store, error_store = _stores(run_id)
    limiter = BrowserExecutionLimiter(1)
    started = asyncio.Event()
    config = """
project: test
name: budget-job
targets:
  - url: https://one.example.com
    fetcher: dynamic
    selectors:
      title: h1
  - url: https://two.example.com
    fetcher: dynamic
    selectors:
      title: h1
execution:
  concurrency: 2
"""

    async def block_target(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    # A frozen budget clock: setup on a slow runner cannot use up the deadline
    # before a target starts; the blocked targets' waits still time out in
    # real time.
    from_settings = RunBudget.from_settings

    def frozen_budget(settings, **kwargs):
        return from_settings(settings, clock=lambda: 0.0, **kwargs)

    with patch("scrapeyard.queue.worker.scrape_target", block_target), patch(
        "scrapeyard.queue.worker.get_settings",
        return_value=_settings(tmp_path, run_max_duration_seconds=0.05),
    ), patch.object(RunBudget, "from_settings", frozen_budget):
        await scrape_task(
            "job-budget",
            config,
            run_id=run_id,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
            browser_limiter=limiter,
        )

    assert started.is_set()
    assert limiter.active == 0
    budget_error = error_store.log_error.await_args.args[0]
    assert budget_error.budget.limit_name == "run_duration_seconds"
    finalization = job_store.finalize_owned_run.await_args.args
    assert finalization[:5] == (
        "job-budget",
        run_id,
        JobStatus.failed.value,
        0,
        1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [-60, 0.05, 86_400])
async def test_submitted_deadline_counts_queue_wait_and_cannot_restart_clock(tmp_path, remaining):
    now = datetime.now(timezone.utc)
    job_store, result_store, error_store = _stores("run-expiring")
    target_started = asyncio.Event()
    config = f"""
project: test
name: budget-job
target:
  url: https://one.example.com
  selectors:
    title: h1
execution:
  deadline_at: {(now + timedelta(seconds=remaining)).isoformat()}
"""

    async def block_target(*_args, budget, **_kwargs):
        assert budget.max_duration_seconds <= min(0.1, max(0, remaining))
        target_started.set()
        await asyncio.Event().wait()

    with patch("scrapeyard.queue.worker.scrape_target", block_target), patch(
        "scrapeyard.queue.worker.get_settings", return_value=_settings(tmp_path, run_max_duration_seconds=0.1),
    ), patch("scrapeyard.queue.worker.utc_now", return_value=now), patch(
        "scrapeyard.queue.worker.observe_run"
    ) as observe_run:
        await scrape_task(
            "job-budget", config, run_id="run-expiring", job_store=job_store,
            result_store=result_store, error_store=error_store,
            circuit_breaker=MagicMock(), rate_limiter=LocalDomainRateLimiter(),
        )
    assert target_started.is_set() == (remaining > 0)
    assert error_store.log_error.await_args.args[0].budget.limit_name == "run_duration_seconds"
    assert result_store.save_result.await_args.args[1]["status"] == "failed"
    assert job_store.finalize_owned_run.await_args.args[:3] == ("job-budget", "run-expiring", "failed")
    # A run that expired in the queue was claimed, so it counts too.
    assert observe_run.call_args.kwargs["status"] == "failed"


def test_submission_deadline_requires_an_explicit_timezone():
    with pytest.raises(ValueError, match="timezone"):
        ExecutionConfig(deadline_at="2026-09-08T12:00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("max_requests", [1, 2])
async def test_submitted_request_cap_is_enforced_and_retained(tmp_path, max_requests):
    job_store, result_store, error_store = _stores("run-requests")
    config = f"""
project: test
name: budget-job
target:
  url: https://one.example.com
  selectors:
    title: h1
execution:
  max_requests: {max_requests}
  max_fetched_bytes: 500
"""
    dispatched = []

    async def fetch(*_args, budget, **_kwargs):
        for n in range(2):
            await budget.reserve_requests()
            dispatched.append(n)
            await budget.consume_fetched_bytes(10)
        return TargetResult(url="https://one.example.com", status="success", data=[{"n": 1}], pages_scraped=1)

    with patch("scrapeyard.queue.worker.scrape_target", fetch), patch(
        "scrapeyard.queue.worker.get_settings", return_value=_settings(tmp_path),
    ):
        await scrape_task(
            "job-budget", config, run_id="run-requests", job_store=job_store,
            result_store=result_store, error_store=error_store,
            circuit_breaker=MagicMock(), rate_limiter=LocalDomainRateLimiter(),
        )
    assert dispatched == list(range(max_requests))
    artifact = result_store.save_result.await_args.args[1]
    assert artifact["status"] == ("failed" if max_requests == 1 else "complete")
    assert artifact["run_budget"]["requests"] == max_requests
    assert artifact["run_budget"]["fetched_bytes"] == max_requests * 10
    assert artifact["run_budget"]["limits"]["max_requests"] == max_requests
    assert artifact["run_budget"]["limits"]["max_fetched_bytes"] == 500


@pytest.mark.asyncio
async def test_budget_failure_handling_crash_still_fails_the_run(tmp_path):
    run_id = "run-budget-handler-crash"
    job_store, result_store, error_store = _stores(run_id)
    config = """
project: test
name: budget-job
target:
  url: https://one.example.com
  selectors:
    title: h1
"""

    async def exceed_record_budget(*_args, budget, **_kwargs):
        budget.reserve_extracted_records(4)
        raise AssertionError("unreachable")

    real_checkpoint = RunActivityGuard.checkpoint

    async def checkpoint_with_transient_failure(self, name):
        if name == "before_budget_failure_persistence":
            raise sqlite3.OperationalError("database is locked")
        await real_checkpoint(self, name)

    with patch("scrapeyard.queue.worker.scrape_target", exceed_record_budget), patch(
        "scrapeyard.queue.worker.get_settings",
        return_value=_settings(tmp_path),
    ), patch.object(RunActivityGuard, "checkpoint", checkpoint_with_transient_failure):
        await scrape_task(
            "job-budget",
            config,
            run_id=run_id,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )

    job_store.finalize_owned_run.assert_not_awaited()
    job_store.fail_owned_run.assert_awaited_once()
    assert job_store.fail_owned_run.await_args.args[:2] == ("job-budget", run_id)
    result_store.delete_result.assert_awaited_once_with("job-budget", run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_write", ["log_error", "save_result"])
async def test_cancellation_during_budget_finalization_still_fails_the_run(
    tmp_path,
    blocked_write,
):
    run_id = "run-budget-cancelled"
    config = """
project: test
name: budget-job
target:
  url: https://one.example.com
  selectors:
    title: h1
"""
    await init_db(str(tmp_path / "db"))
    job_store = SQLiteJobStore()
    await job_store.save_job(
        make_job(
            job_id="job-budget",
            name="budget-job",
            config_yaml=config,
            current_run_id=run_id,
            current_trigger="adhoc",
        )
    )
    _, result_store, error_store = _stores(run_id)
    blocked = asyncio.Event()

    async def block_forever(*_args, **_kwargs):
        blocked.set()
        await asyncio.Event().wait()

    store = error_store if blocked_write == "log_error" else result_store
    getattr(store, blocked_write).side_effect = block_forever

    async def exceed_record_budget(*_args, budget, **_kwargs):
        budget.reserve_extracted_records(4)
        raise AssertionError("unreachable")

    with patch("scrapeyard.queue.worker.scrape_target", exceed_record_budget), patch(
        "scrapeyard.queue.worker.get_settings",
        return_value=_settings(tmp_path),
    ):
        task = asyncio.create_task(
            scrape_task(
                "job-budget",
                config,
                run_id=run_id,
                job_store=job_store,
                result_store=result_store,
                error_store=error_store,
                circuit_breaker=MagicMock(),
                rate_limiter=LocalDomainRateLimiter(),
            )
        )
        await asyncio.wait_for(blocked.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run = await job_store.get_job_run("job-budget", run_id)
    assert run is not None
    assert run.status is JobStatus.failed
    assert (await job_store.get_job("job-budget")).status is JobStatus.failed
