"""Tests for scrape_task crash recovery and duplicate-delivery guards."""

from __future__ import annotations

import asyncio
import gc
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName
from scrapeyard.config.schema import (
    FailStrategy,
    FetcherType,
    OnEmptyAction,
    PageCacheMode,
    WebhookConfig,
)
from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.engine.resilience import CircuitBreaker, CircuitProbe, CircuitState
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import ErrorType, Job, JobStatus
from scrapeyard.queue.browser_limiter import BrowserExecutionLimiter
from scrapeyard.queue.worker import scrape_task
from scrapeyard.storage.database import init_db
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.types import RunOwnershipError
from tests.unit.worker_helpers import (
    SIMPLE_YAML,
    make_config_mock,
    make_job,
    make_settings_mock,
    make_target,
    run_scrape_task,
)


async def _seed_sqlite_job(
    tmp_path,
    *,
    job_id: str,
    run_id: str,
    config_yaml: str,
    current_trigger: str | None = None,
) -> SQLiteJobStore:
    await init_db(str(tmp_path / "db"))
    job_store = SQLiteJobStore()
    await job_store.save_job(
        Job(
            job_id=job_id,
            project="test",
            name=job_id,
            config_yaml=config_yaml,
            current_run_id=run_id,
            current_trigger=current_trigger,
        )
    )
    return job_store


def _make_bad_and_good_scraper():
    async def scrape_side_effect(target_cfg, *_args, **_kwargs):
        if target_cfg.url == "http://bad.example":
            raise RuntimeError("browser closed")
        return TargetResult(
            url=target_cfg.url, status="success", data=[{"title": "ok"}], pages_scraped=1
        )

    return scrape_side_effect


async def test_bad_persisted_yaml_creates_durable_preclaim_failure_run(tmp_path):
    invalid_yaml = "not: valid: yaml: config: missing: project"
    job_store = await _seed_sqlite_job(
        tmp_path, job_id="bad-config-job", run_id="bad-config-run", config_yaml=invalid_yaml
    )
    error_store, result_store = AsyncMock(), AsyncMock()
    error_store.count_errors_for_run.return_value = 0
    result_store.delete_result.return_value = False

    await scrape_task(
        "bad-config-job",
        invalid_yaml,
        run_id="bad-config-run",
        job_store=job_store,
        result_store=result_store,
        error_store=error_store,
        circuit_breaker=MagicMock(),
        rate_limiter=LocalDomainRateLimiter(),
    )

    job = await job_store.get_job("bad-config-job")
    run = await job_store.get_job_run("bad-config-job", "bad-config-run")
    assert job.status is JobStatus.failed
    assert run is not None and run.status is JobStatus.failed
    assert run.failure_code == "preclaim_execution_failure"


async def test_persisted_surrogate_config_fails_before_any_record_is_written(tmp_path):
    # Accepted before submission rejected surrogates; its records would make
    # every GET /results for the run fail to encode.
    surrogate_yaml = SIMPLE_YAML.replace("t: h1", '"\\ud800": h1')
    assert surrogate_yaml != SIMPLE_YAML
    job_store = await _seed_sqlite_job(
        tmp_path, job_id="surrogate-job", run_id="surrogate-run", config_yaml=surrogate_yaml
    )
    error_store, result_store, fetch = AsyncMock(), AsyncMock(), AsyncMock()
    error_store.count_errors_for_run.return_value = 0
    result_store.delete_result.return_value = False

    with patch("scrapeyard.queue.worker.scrape_target", fetch):
        await scrape_task(
            "surrogate-job",
            surrogate_yaml,
            run_id="surrogate-run",
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )

    run = await job_store.get_job_run("surrogate-job", "surrogate-run")
    assert run is not None and run.status is JobStatus.failed
    fetch.assert_not_awaited()
    result_store.save_result.assert_not_awaited()


@pytest.mark.parametrize("blocked_write", ["count_errors_for_run", "delete_result"])
async def test_cancellation_while_a_crash_is_recorded_still_fails_the_run(tmp_path, blocked_write):
    job_store = await _seed_sqlite_job(
        tmp_path,
        job_id="crash-job",
        run_id="crash-run",
        config_yaml=SIMPLE_YAML,
        current_trigger="adhoc",
    )
    error_store, result_store = AsyncMock(), AsyncMock()
    blocked = asyncio.Event()

    async def block_once(*_args, **_kwargs):
        # Only the crash handler's own write stalls; recovery's goes through.
        if blocked.is_set():
            return 0
        blocked.set()
        await asyncio.Event().wait()

    store = error_store if blocked_write == "count_errors_for_run" else result_store
    getattr(store, blocked_write).side_effect = block_once
    if blocked_write != "count_errors_for_run":
        error_store.count_errors_for_run.return_value = 0

    with patch(
        "scrapeyard.queue.worker.process_all_targets", side_effect=RuntimeError("engine crashed")
    ):
        task = asyncio.create_task(
            scrape_task(
                "crash-job",
                SIMPLE_YAML,
                run_id="crash-run",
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

    run = await job_store.get_job_run("crash-job", "crash-run")
    assert run is not None and run.status is JobStatus.failed
    assert (await job_store.get_job("crash-job")).status is JobStatus.failed


async def test_scrape_task_skips_completed_duplicate_run():
    job = make_job(job_id="test-job-1", name="crash-test", status=JobStatus.complete, current_run_id="run-1")
    job_store, result_store, error_store = AsyncMock(), AsyncMock(), AsyncMock()
    job_store.get_job.return_value = job

    await scrape_task(
        job.job_id,
        SIMPLE_YAML,
        run_id="run-1",
        job_store=job_store,
        result_store=result_store,
        error_store=error_store,
        circuit_breaker=MagicMock(),
        rate_limiter=LocalDomainRateLimiter(),
    )

    result_store.save_result.assert_not_called()
    error_store.log_errors.assert_not_called()


async def test_scrape_task_discards_result_when_finalization_loses_ownership():
    job_store = AsyncMock()
    job_store.get_job.return_value = make_job(
        job_id="test-job-1", name="crash-test", current_run_id="run-1"
    )
    job_store.claim_run.return_value = True
    job_store.finalize_owned_run.side_effect = RunOwnershipError("finalize", "test-job-1", "run-1")
    webhook_dispatcher = AsyncMock()
    cfg = make_config_mock(webhook=WebhookConfig(url="https://hooks.example.com/callback"))

    with patch("scrapeyard.queue.worker.observe_run") as observe_run:
        outcome = await run_scrape_task(
            cfg,
            [TargetResult(url="http://example.com", status="success", data=[{"title": "ok"}])],
            job_id="test-job-1",
            run_id="run-1",
            job_store=job_store,
            webhook_dispatcher=webhook_dispatcher,
        )

    outcome.result_store.save_result.assert_awaited_once()
    outcome.result_store.delete_result.assert_awaited_once_with("test-job-1", "run-1")
    job_store.finalize_owned_run.assert_awaited_once()
    job_store.fail_owned_run.assert_not_awaited()
    webhook_dispatcher.notify.assert_not_awaited()
    assert observe_run.call_args.kwargs["status"] == "ignored"


async def test_scrape_task_never_reclaims_running_job_inside_worker():
    stale_job = make_job(
        job_id="test-job-1",
        name="crash-test",
        status=JobStatus.running,
        current_run_id="run-3",
        updated_at=datetime.now(timezone.utc) - timedelta(seconds=600),
    )
    job_store, result_store = AsyncMock(), AsyncMock()
    job_store.get_job.return_value = stale_job

    with patch(
        "scrapeyard.queue.worker.scrape_target",
        new=AsyncMock(
            return_value=TargetResult(
                url="http://x", status="failed", data=[], errors=["boom"], error_detail="boom"
            )
        ),
    ):
        await scrape_task(
            stale_job.job_id,
            SIMPLE_YAML,
            run_id="run-3",
            job_store=job_store,
            result_store=result_store,
            error_store=AsyncMock(),
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )

    job_store.claim_run.assert_not_awaited()
    job_store.recover_stale_run.assert_not_awaited()
    result_store.save_result.assert_not_awaited()


async def test_scrape_task_batches_multiple_target_errors():
    fail_result = TargetResult(
        url="http://example.com",
        status="failed",
        data=[],
        errors=["timeout", "proxy refused"],
        pages_scraped=0,
        error_type=ErrorType.timeout,
    )
    outcome = await run_scrape_task(make_config_mock(), [fail_result])

    outcome.error_store.log_errors.assert_called_once()
    logged_errors = outcome.error_store.log_errors.call_args[0][0]
    assert [record.error_message for record in logged_errors] == ["timeout", "proxy refused"]


async def test_scrape_task_converts_unexpected_target_exception_to_partial_result():
    cfg = make_config_mock(
        targets=[make_target("http://bad.example"), make_target("http://good.example")],
        fail_strategy=FailStrategy.partial,
    )
    cfg.execution.concurrency = 2

    outcome = await run_scrape_task(cfg, _make_bad_and_good_scraper())
    output_data = outcome.saved_artifact

    assert output_data["status"] == JobStatus.partial.value
    assert output_data["results"]["good.example"]["status"] == "success"
    assert output_data["results"]["good.example"]["data"] == [{"title": "ok"}]
    assert output_data["results"]["bad.example"]["status"] == "failed"
    assert output_data["results"]["bad.example"]["data"] == []
    assert output_data["results"]["bad.example"]["error_type"] is not None
    assert output_data["results"]["bad.example"]["error_detail"] == "RuntimeError: browser closed"
    bad_summary = next(t for t in output_data["targets"] if t["url"] == "http://bad.example")
    assert bad_summary["status"] == "failed"
    assert bad_summary["error_type"] is not None
    assert bad_summary["errors"] == ["RuntimeError: browser closed"]
    assert outcome.final_status == JobStatus.partial

    outcome.error_store.log_errors.assert_awaited_once()
    logged_errors = outcome.error_store.log_errors.call_args.args[0]
    assert len(logged_errors) == 1
    assert logged_errors[0].target_url == "http://bad.example"
    assert logged_errors[0].error_type is not None
    assert logged_errors[0].error_message == "RuntimeError: browser closed"
    outcome.circuit_breaker.record_failure.assert_not_called()


async def test_unexpected_target_exception_redacts_url_userinfo():
    async def raise_proxy_error(*_args, **_kwargs):
        raise RuntimeError("proxy http://user:pass@proxy.example:8080 refused")

    cfg = make_config_mock(targets=[make_target("http://bad.example")])
    outcome = await run_scrape_task(cfg, raise_proxy_error)

    target = outcome.saved_artifact["targets"][0]
    assert "user:pass" not in target["error_detail"]
    assert "user:pass" not in target["errors"][0]
    assert "http://proxy.example:8080" in target["error_detail"]
    logged_errors = outcome.error_store.log_errors.call_args.args[0]
    assert "user:pass" not in logged_errors[0].error_message


async def test_unexpected_target_exception_respects_all_or_nothing_strategy():
    cfg = make_config_mock(
        targets=[make_target("http://bad.example"), make_target("http://good.example")],
        fail_strategy=FailStrategy.all_or_nothing,
    )
    cfg.execution.concurrency = 2

    outcome = await run_scrape_task(cfg, _make_bad_and_good_scraper())
    output_data = outcome.saved_artifact

    assert output_data["status"] == JobStatus.failed.value
    assert output_data["results"] == {}
    assert {target["status"] for target in output_data["targets"]} == {"success", "failed"}
    good_summary = next(t for t in output_data["targets"] if t["url"] == "http://good.example")
    assert good_summary["observed_count"] == 1
    assert outcome.result_store.save_result.call_args.kwargs["record_count"] == 0
    assert outcome.final_status == JobStatus.failed


async def test_target_task_cancellation_still_propagates():
    result_store = AsyncMock()

    async def cancel_scrape(*_args, **_kwargs):
        raise asyncio.CancelledError()

    cfg = make_config_mock(targets=[make_target("http://cancelled.example")])
    with pytest.raises(asyncio.CancelledError):
        await run_scrape_task(cfg, cancel_scrape, result_store=result_store)

    result_store.save_result.assert_not_called()
    assert not any(
        task.get_name().startswith("scrapeyard-heartbeat-") and not task.done()
        for task in asyncio.all_tasks()
    )


async def test_sustained_heartbeat_failure_cancels_targets_without_stale_mutation():
    job = make_job(job_id="job-lease-loss", name="lease-loss", current_run_id="run-lease-loss")
    job_store, result_store, webhook_dispatcher = AsyncMock(), AsyncMock(), AsyncMock()
    job_store.get_job.return_value = job
    job_store.claim_run.return_value = True
    job_store.heartbeat_run.side_effect = OSError("database unavailable")
    limiter = BrowserExecutionLimiter(1)
    target_started = asyncio.Event()
    target = MagicMock(url="https://browser.example", fetcher=FetcherType.dynamic, proxy=None)
    config = make_config_mock(
        targets=[target], webhook=WebhookConfig(url="https://hooks.example.com/callback")
    )

    async def _block_target(*_args, **_kwargs):
        target_started.set()
        await asyncio.Event().wait()

    # The lease allows 30 ms. A full-generation collection in a long test
    # session can pause the loop for longer and end it after one attempt.
    gc.collect()
    gc.disable()
    try:
        task = asyncio.create_task(
            run_scrape_task(
                config,
                _block_target,
                job_id=job.job_id,
                run_id="run-lease-loss",
                job=job,
                job_store=job_store,
                result_store=result_store,
                browser_limiter=limiter,
                webhook_dispatcher=webhook_dispatcher,
                settings=make_settings_mock(
                    workers_heartbeat_interval_seconds=0.01,
                    workers_running_heartbeat_timeout_seconds=0.03,
                ),
            )
        )
        await asyncio.wait_for(target_started.wait(), timeout=1)
        await asyncio.wait_for(task, timeout=1)
    finally:
        gc.enable()

    assert job_store.heartbeat_run.await_count >= 3
    job_store.finalize_owned_run.assert_not_awaited()
    job_store.fail_owned_run.assert_not_awaited()
    webhook_dispatcher.notify.assert_not_awaited()
    result_store.delete_result.assert_awaited_once_with(job.job_id, "run-lease-loss")
    assert limiter.active == 0
    assert not any(
        pending.get_name().startswith("scrapeyard-heartbeat-") and not pending.done()
        for pending in asyncio.all_tasks()
    )


async def test_browser_fetch_deadline_preserves_closed_circuit_failures():
    circuit_breaker = CircuitBreaker(3, 60)
    circuit_breaker.record_failure("browser.example")
    circuit_breaker.record_failure("browser.example")
    target = make_target("https://browser.example")
    target.fetcher = FetcherType.dynamic

    async def _budget_exceeded(*_args, **_kwargs):
        raise BudgetExceeded(BudgetLimitName.run_duration_seconds, 1, 1)

    await run_scrape_task(make_config_mock(targets=[target]), _budget_exceeded, circuit_breaker=circuit_breaker)

    assert circuit_breaker.state("browser.example") is CircuitState.closed
    circuit_breaker.record_failure("browser.example")
    assert circuit_breaker.state("browser.example") is CircuitState.open


async def test_half_open_browser_fetch_deadline_aborts_probe_without_closing():
    clock = [0.0]
    circuit_breaker = CircuitBreaker(1, 10, clock=lambda: clock[0])
    circuit_breaker.record_failure("browser.example")
    clock[0] = 10.0
    target = make_target("https://browser.example")
    target.fetcher = FetcherType.dynamic

    async def _budget_exceeded(*_args, **_kwargs):
        raise BudgetExceeded(BudgetLimitName.run_duration_seconds, 1, 1)

    await run_scrape_task(make_config_mock(targets=[target]), _budget_exceeded, circuit_breaker=circuit_breaker)

    assert circuit_breaker.state("browser.example") is CircuitState.open
    assert isinstance(circuit_breaker.check("browser.example"), CircuitProbe)


@pytest.mark.parametrize(
    "retried",
    [
        TargetResult(url="https://replay.example", status="success", data=[{"t": "ok"}]),
        TargetResult(
            url="https://replay.example",
            status="failed",
            http_status=503,
            error_type=ErrorType.http_error,
            errors=["HTTP 503"],
        ),
    ],
)
async def test_replayed_validation_retry_leaves_the_circuit_breaker_alone(retried):
    circuit_breaker = MagicMock()
    circuit_breaker.check.return_value = None
    config = make_config_mock(
        targets=[make_target("https://replay.example")],
        validation_overrides={"min_results": 1, "on_empty": OnEmptyAction.retry},
    )
    config.execution.page_cache = PageCacheMode.replay
    first = TargetResult(url="https://replay.example", status="success", data=[])

    outcome = await run_scrape_task(
        config,
        [first, retried],
        job_id="job-replay",
        run_id="run-replay",
        circuit_breaker=circuit_breaker,
    )

    logged = [
        record
        for call in outcome.error_store.log_errors.await_args_list
        for record in call.args[0]
    ]
    # The retry's failure is still recorded; only the circuit is left alone.
    assert len(logged) == (1 if retried.is_success else 2)
    circuit_breaker.record_success.assert_not_called()
    circuit_breaker.record_failure.assert_not_called()
