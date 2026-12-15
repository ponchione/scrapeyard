"""Regression tests for queue, worker, reconciliation, scheduler, and common fixes."""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from arq.connections import RedisSettings

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.common.crontab import standard_day_of_week
from scrapeyard.common.json_encoding import compact_json_bytes, compact_json_size
from scrapeyard.common.settings import ServiceSettings
from scrapeyard.config.schema import (
    FetcherType,
    GroupBy,
    OnEmptyAction,
    ScrapeConfig,
    WebhookConfig,
)
from scrapeyard.engine.browser_pool import BrowserPool
from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.engine.resilience import CircuitBreaker
from scrapeyard.engine.scraper import TargetResult, TargetStatus
from scrapeyard.models.job import ActionTaken, ErrorType, Job, JobRun, JobStatus
from scrapeyard.queue import worker as worker_module
from scrapeyard.queue.browser_limiter import BrowserExecutionLimiter
from scrapeyard.queue.cancellation import QueueCancellationOutcome
from scrapeyard.queue.error_records import TargetErrorRecorder
from scrapeyard.queue.heartbeat import RunHeartbeat
from scrapeyard.queue.memory import memory_headroom_mb
from scrapeyard.queue.pool import WorkerPool
from scrapeyard.queue.running_reconciliation import reconcile_stale_running_jobs
from scrapeyard.queue.terminal_reconciliation import (
    TerminalIntentReconciliationError,
    TerminalIntentReconciliationSummary,
    reconcile_terminal_webhook_intents,
)
from scrapeyard.queue.validation_policy import apply_validation
from scrapeyard.queue.worker import scrape_task
from scrapeyard.queue.worker_context import PersistedJobResult
from scrapeyard.queue.worker_output import format_output, materialize_output_artifact
from scrapeyard.queue.worker_recovery import handle_worker_cancellation
from scrapeyard.scheduler.cron import SchedulerService
from scrapeyard.storage.types import (
    SaveResultMeta,
    TerminalIntentAction,
    TerminalIntentReconcileResult,
    TerminalWebhookCandidate,
)
from tests.factories import make_budget
from tests.unit.worker_helpers import (
    make_config_mock,
    make_job,
    make_settings_mock,
    make_target,
    run_scrape_task,
)

NOW = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)
CONFIG_YAML = """
project: test
name: scheduled-job
target:
  url: https://example.com
  selectors:
    title: h1
"""


def _scheduled_job(
    *,
    status: JobStatus = JobStatus.running,
    run_id: str | None = "run-stale",
    schedule_enabled: bool = True,
) -> Job:
    return Job(
        job_id="job-1",
        project="test",
        name="scheduled-job",
        status=status,
        config_yaml=CONFIG_YAML,
        updated_at=NOW,
        schedule_cron="*/5 * * * *",
        schedule_enabled=schedule_enabled,
        current_run_id=run_id,
        current_trigger="scheduled" if run_id is not None else None,
    )


def _stale_run(run_id: str = "run-stale") -> JobRun:
    return JobRun(
        run_id=run_id,
        job_id="job-1",
        status=JobStatus.running,
        trigger="scheduled",
        config_hash="hash",
        started_at=NOW - timedelta(minutes=30),
        heartbeat_at=NOW - timedelta(seconds=601),
    )


# ---------------------------------------------------------------------------
# BUG-1, BUG-2, PERF-6, PERF-7: Scheduler & Reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("post_recovery", "expect_removed"),
    [
        ("deleted", True),
        (JobStatus.cancelled, True),
        (JobStatus.deleting, True),
        ("disabled", False),
        (JobStatus.queued, False),
        (JobStatus.running, False),
    ],
)
async def test_scheduler_post_stale_recovery_rechecks_lifecycle_and_active_state(
    post_recovery: str | JobStatus,
    expect_removed: bool,
) -> None:
    job_store = AsyncMock()
    stale = _scheduled_job(status=JobStatus.running, run_id="run-stale")
    if post_recovery == "deleted":
        job_store.get_job.side_effect = [stale, KeyError("job-1")]
    elif post_recovery == "disabled":
        job_store.get_job.side_effect = [
            stale,
            _scheduled_job(status=JobStatus.failed, run_id="run-stale", schedule_enabled=False),
        ]
    else:
        assert isinstance(post_recovery, JobStatus)
        job_store.get_job.side_effect = [
            stale,
            _scheduled_job(status=post_recovery, run_id="run-other"),
        ]
    job_store.get_job_run.return_value = _stale_run()
    job_store.recover_stale_run.return_value = True
    pool = MagicMock(enqueue=AsyncMock())
    svc = SchedulerService(worker_pool=pool, job_store=job_store, jitter_max_seconds=0)
    svc.register_job("job-1", "*/5 * * * *")

    with patch("scrapeyard.scheduler.cron.utc_now", return_value=NOW):
        result = await svc._trigger_job("job-1")

    assert result is None
    job_store.queue_run.assert_not_awaited()
    pool.enqueue.assert_not_awaited()
    if expect_removed:
        assert svc._scheduler.get_job("job-1") is None
    else:
        assert svc._scheduler.get_job("job-1") is not None


@pytest.mark.asyncio
async def test_scheduler_contains_terminal_reconciliation_error_and_notifies_repaired() -> None:
    job_store = AsyncMock()
    stale = _scheduled_job(status=JobStatus.running, run_id="run-stale")
    recovered = _scheduled_job(status=JobStatus.failed, run_id="run-stale")
    job_store.get_job.side_effect = [stale, recovered]
    job_store.get_job_run.return_value = _stale_run()
    job_store.recover_stale_run.return_value = True
    job_store.queue_run.return_value = True
    pool = MagicMock(enqueue=AsyncMock())
    result_store = AsyncMock()
    notifier = AsyncMock()
    svc = SchedulerService(
        worker_pool=pool,
        job_store=job_store,
        result_store=result_store,
        webhook_notifier=notifier,
        reconcile_batch_size=25,
        jitter_max_seconds=0,
    )
    partial_error = TerminalIntentReconciliationError(
        "unrelated broken candidate",
        summary=TerminalIntentReconciliationSummary(inspected=2, repaired=1),
    )

    with (
        patch("scrapeyard.scheduler.cron.utc_now", return_value=NOW),
        patch("scrapeyard.scheduler.cron.generate_run_id", return_value="run-healthy"),
        patch(
            "scrapeyard.scheduler.cron.reconcile_terminal_webhook_intents",
            new=AsyncMock(side_effect=partial_error),
        ) as reconcile_mock,
    ):
        outcome = await svc._trigger_job("job-1")

    assert outcome is not None and outcome[0] == "run-healthy"
    reconcile_mock.assert_awaited_once_with(
        job_store=job_store,
        result_store=result_store,
        batch_size=25,
    )
    notifier.notify.assert_awaited_once_with()
    pool.enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_running_reconciliation_notifies_webhook_on_partial_failure() -> None:
    job_store = AsyncMock()
    job_store.recover_stale_running_jobs.return_value = []
    notifier = AsyncMock()
    partial_error = TerminalIntentReconciliationError(
        "one broken row",
        summary=TerminalIntentReconciliationSummary(inspected=2, repaired=1),
    )

    with (
        patch(
            "scrapeyard.queue.running_reconciliation.reconcile_terminal_webhook_intents",
            new=AsyncMock(side_effect=partial_error),
        ),
        pytest.raises(TerminalIntentReconciliationError) as exc_info,
    ):
        await reconcile_stale_running_jobs(
            job_store=job_store,
            result_store=AsyncMock(),
            heartbeat_timeout_seconds=600,
            batch_size=10,
            webhook_notifier=notifier,
            now=NOW,
        )

    assert exc_info.value.summary.repaired == 1
    notifier.notify.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_terminal_reconciliation_attaches_summary_and_skips_load_config_without_webhook() -> None:
    no_webhook_yaml = CONFIG_YAML
    no_webhook_candidate = TerminalWebhookCandidate(
        job_id="job-1",
        project="test",
        name="job-1",
        run_id="run-1",
        status=JobStatus.complete,
        config_yaml=no_webhook_yaml,
        config_hash=hashlib.sha256(no_webhook_yaml.encode()).hexdigest(),
        has_config_snapshot=True,
        parent_status=JobStatus.complete,
        current_run_id="run-1",
        started_at=NOW,
        heartbeat_at=NOW,
        completed_at=NOW,
        record_count=1,
        error_count=0,
        existing_delivery_id=None,
        existing_delivery_status=None,
        existing_delivery_scrubbed_at=None,
    )
    broken_yaml = "not: [valid: yaml"
    broken_candidate = TerminalWebhookCandidate(
        job_id="job-2",
        project="test",
        name="job-2",
        run_id="run-2",
        status=JobStatus.complete,
        config_yaml=broken_yaml,
        config_hash=hashlib.sha256(broken_yaml.encode()).hexdigest(),
        has_config_snapshot=True,
        parent_status=JobStatus.complete,
        current_run_id="run-2",
        started_at=NOW,
        heartbeat_at=NOW,
        completed_at=NOW,
        record_count=0,
        error_count=0,
        existing_delivery_id=None,
        existing_delivery_status=None,
        existing_delivery_scrubbed_at=None,
    )
    job_store = AsyncMock()
    job_store.list_terminal_webhook_candidates.return_value = [
        no_webhook_candidate,
        broken_candidate,
    ]
    job_store.reconcile_terminal_webhook_candidate.return_value = TerminalIntentReconcileResult(
        action=TerminalIntentAction.not_required,
        parent_converged=False,
    )
    job_store.mark_terminal_webhook_reconciliation_failure.return_value = True

    called_with: list[str] = []

    def _spy_load_config(yaml_text: str):
        called_with.append(yaml_text)
        raise ValueError("invalid yaml")

    with (
        patch("scrapeyard.queue.terminal_reconciliation.load_config", side_effect=_spy_load_config),
        pytest.raises(TerminalIntentReconciliationError) as exc_info,
    ):
        await reconcile_terminal_webhook_intents(
            job_store=job_store,
            result_store=AsyncMock(),
        )

    # PERF-6: candidate without webhook skipped full load_config; broken YAML still failed closed.
    assert called_with == [broken_yaml]
    assert exc_info.value.summary.inspected == 2
    assert exc_info.value.summary.not_required == 1


@pytest.mark.asyncio
async def test_manual_trigger_avoids_duplicate_active_run_query() -> None:
    job_store = AsyncMock()
    stale = _scheduled_job(status=JobStatus.running, run_id="run-stale")
    recovered = _scheduled_job(status=JobStatus.failed, run_id="run-stale")
    job_store.get_job.side_effect = [stale, recovered]
    job_store.get_job_run.return_value = _stale_run()
    job_store.recover_stale_run.return_value = True
    job_store.queue_run.return_value = True
    pool = MagicMock(enqueue=AsyncMock())
    svc = SchedulerService(worker_pool=pool, job_store=job_store, jitter_max_seconds=0)

    with (
        patch("scrapeyard.scheduler.cron.utc_now", return_value=NOW),
        patch("scrapeyard.scheduler.cron.generate_run_id", return_value="run-manual"),
    ):
        run_id, _ = await svc.trigger_job_now("job-1")

    assert run_id == "run-manual"
    job_store.get_job_run.assert_awaited_once_with("job-1", "run-stale")


# ---------------------------------------------------------------------------
# BUG-3 & ACC-1: Heartbeat
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_heartbeat_stop_waits_through_caller_cancel_and_reraises() -> None:
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def _slow_cleanup_task() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            cleanup_finished.set()
            raise

    heartbeat = RunHeartbeat(
        job_store=AsyncMock(),
        job_id="job-1",
        run_id="run-1",
        last_success_at=NOW,
        interval_seconds=30,
        timeout_seconds=90,
    )
    heartbeat._task = asyncio.create_task(_slow_cleanup_task())
    await asyncio.sleep(0)

    stopper = asyncio.create_task(heartbeat.stop())
    await asyncio.wait_for(cleanup_started.wait(), timeout=1)
    stopper.cancel()
    await asyncio.sleep(0)
    assert not stopper.done()
    assert not cleanup_finished.is_set()

    allow_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await stopper
    assert cleanup_finished.is_set()
    assert heartbeat.task is None


@pytest.mark.asyncio
async def test_a5_heartbeat_stop_preserves_caller_cancel_on_same_tick_as_task_exit() -> None:
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def _slow_cleanup_task() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise

    heartbeat = RunHeartbeat(
        job_store=AsyncMock(),
        job_id="job-1",
        run_id="run-1",
        last_success_at=NOW,
        interval_seconds=30,
        timeout_seconds=90,
    )
    heartbeat._task = asyncio.create_task(_slow_cleanup_task())
    await asyncio.sleep(0)

    stopper = asyncio.create_task(heartbeat.stop())
    await asyncio.wait_for(cleanup_started.wait(), timeout=1)
    # Same-tick race: task finishes via CancelledError AND caller cancels stopper in one tick.
    allow_cleanup.set()
    stopper.cancel()

    with pytest.raises(asyncio.CancelledError):
        await stopper
    assert heartbeat.task is None


@pytest.mark.asyncio
async def test_heartbeat_anchors_lease_monotonic_before_slow_write() -> None:
    clock = [0.0]
    ticks: asyncio.Queue[None] = asyncio.Queue()

    async def _wait(_delay: float) -> None:
        await ticks.get()

    writes = 0

    async def _heartbeat_run(_job_id: str, _run_id: str, _at: datetime) -> None:
        nonlocal writes
        writes += 1
        if writes == 1:
            # First write took 25s to complete; persisted timestamp was t=30.
            clock[0] += 25.0
            return
        raise OSError("db locked")

    store = AsyncMock()
    store.heartbeat_run.side_effect = _heartbeat_run
    owner = asyncio.create_task(asyncio.Event().wait())
    heartbeat = RunHeartbeat(
        job_store=store,
        job_id="job-1",
        run_id="run-1",
        last_success_at=NOW,
        interval_seconds=30,
        timeout_seconds=90,
        monotonic=lambda: clock[0],
        utc_clock=lambda: NOW + timedelta(seconds=clock[0]),
        wait=_wait,
    )
    heartbeat.start(owner_task=owner)
    try:
        clock[0] = 30.0
        ticks.put_nowait(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert heartbeat.ownership_lost is False
        # Lease started at attempt_monotonic=30.0 (not 55.0); at t=120.0 elapsed is 90s >= timeout!
        clock[0] = 120.0
        ticks.put_nowait(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert heartbeat.ownership_lost is True
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        await heartbeat.stop()


# ---------------------------------------------------------------------------
# BUG-4, BUG-9, DEAD-1: Budgets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_budget_wait_for_owned_propagates_caller_cancel_during_owned_cleanup() -> None:
    budget = make_budget(max_duration_seconds=0.01)
    cancel_seen = asyncio.Event()
    release = asyncio.Event()

    async def _owned_task() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            await release.wait()
            raise

    caller = asyncio.create_task(budget.wait_for_owned(_owned_task()))
    await asyncio.wait_for(cancel_seen.wait(), timeout=1)
    caller.cancel()
    await asyncio.sleep(0)
    assert not caller.done()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.asyncio
async def test_a5_budget_wait_for_owned_preserves_caller_cancel_on_same_tick_as_owned_exit() -> None:
    budget = make_budget(max_duration_seconds=0.01)
    cancel_seen = asyncio.Event()
    release = asyncio.Event()

    async def _owned_task() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            await release.wait()
            raise

    caller = asyncio.create_task(budget.wait_for_owned(_owned_task()))
    await asyncio.wait_for(cancel_seen.wait(), timeout=1)
    # Same-tick race: owned task finishes via CancelledError AND caller cancels wait_for_owned
    # in the exact same event-loop tick.
    release.set()
    caller.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.asyncio
async def test_budget_preserves_prior_exhaustion_and_checks_deadline_under_lock() -> None:
    budget = make_budget(max_requests=1, max_duration_seconds=0.02, max_fetched_bytes=100)
    await budget.reserve_requests(1)
    with pytest.raises(BudgetExceeded) as req_exc:
        await budget.reserve_requests(1)
    assert req_exc.value.limit_name is BudgetLimitName.requests

    # Check fetched capacity inside lock sees already-exhausted requests limit.
    with pytest.raises(BudgetExceeded) as cap_exc:
        await budget.check_fetched_capacity(10)
    assert cap_exc.value.limit_name is BudgetLimitName.requests

    # wait_for must not overwrite non-duration exhaustion with run_duration_seconds.
    now = [0.0]
    shared_budget = RunBudget(
        max_duration_seconds=0.02,
        max_fetched_bytes=100,
        max_extracted_records=10,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=100,
        max_requests=1,
        clock=lambda: now[0],
    )
    await shared_budget.reserve_requests(1)

    async def _block_and_exhaust() -> None:
        with pytest.raises(BudgetExceeded):
            await shared_budget.reserve_requests(1)
        await asyncio.Event().wait()

    with pytest.raises(BudgetExceeded) as wait_exc:
        await shared_budget.wait_for(_block_and_exhaust())
    assert wait_exc.value.limit_name is BudgetLimitName.requests
    assert not hasattr(BudgetExceeded, "as_dict")


# ---------------------------------------------------------------------------
# BUG-5, BUG-10, BUG-11, DEAD-5: WorkerPool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pool_start_closes_redis_when_cancelled_during_abandoned_release(monkeypatch) -> None:
    pool = WorkerPool(
        max_concurrent=1,
        max_browsers=1,
        memory_limit_mb=0,
        redis_settings=RedisSettings(host="localhost"),
        queue_name="test-q",
    )
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def _zrange(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def _aclose(**_kwargs):
        closed.set()

    fake_redis = MagicMock(zrange=AsyncMock(side_effect=_zrange), aclose=AsyncMock(side_effect=_aclose))
    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: SimpleNamespace(workers_redis_connect_timeout_seconds=1.0),
    )
    with patch("scrapeyard.queue.pool.create_pool", new=AsyncMock(return_value=fake_redis)):
        task = asyncio.create_task(pool.start())
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert closed.is_set()
    fake_redis.aclose.assert_awaited_once_with(close_connection_pool=True)


@pytest.mark.asyncio
async def test_pool_stop_cancels_runner_without_main_task_and_handles_late_tasks(monkeypatch) -> None:
    pool = WorkerPool(
        max_concurrent=2,
        max_browsers=1,
        memory_limit_mb=0,
        redis_settings=RedisSettings(host="localhost"),
        queue_name="test-q",
    )
    late_task_holder: list[asyncio.Task[None]] = []

    async def _runner_without_main_task() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            late = asyncio.create_task(asyncio.Event().wait())
            late_task_holder.append(late)
            worker.tasks["late"] = late
            raise

    close_mock = AsyncMock()
    worker = SimpleNamespace(
        allow_pick_jobs=True,
        tasks={},
        main_task=None,
        close=close_mock,
    )
    runner = asyncio.create_task(_runner_without_main_task())
    await asyncio.sleep(0)
    pool._started = True
    pool._worker = worker  # type: ignore[assignment]
    pool._runner_task = runner
    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: SimpleNamespace(workers_shutdown_grace_seconds=1.0),
    )

    await pool.stop()

    assert runner.cancelled()
    assert len(late_task_holder) == 1 and late_task_holder[0].cancelled()
    close_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_priority_worker_respects_allow_pick_jobs_during_poll_and_start_jobs(monkeypatch) -> None:
    redis = MagicMock()
    redis.zrange = AsyncMock(return_value=[])
    redis.zcount = AsyncMock(return_value=0)
    redis.zmscore = AsyncMock(return_value=[1.0])
    pool = WorkerPool(
        max_concurrent=2,
        max_browsers=1,
        memory_limit_mb=0,
        redis_settings=RedisSettings(host="localhost"),
        queue_name="test-q",
    )

    def _discard_task(coro, *_args, **_kwargs):
        coro.close()
        task = MagicMock()
        task.done.return_value = True
        return task

    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: SimpleNamespace(workers_redis_connect_timeout_seconds=1.0),
    )
    with (
        patch("scrapeyard.queue.pool.create_pool", new=AsyncMock(return_value=redis)),
        patch("scrapeyard.queue.pool.asyncio.create_task", side_effect=_discard_task),
    ):
        await pool.start()

    worker = pool._worker
    assert worker is not None
    worker.job_counter = 0
    worker.tasks = {}
    base_start = AsyncMock()
    monkeypatch.setattr("arq.worker.Worker.start_jobs", base_start)
    monkeypatch.setattr("arq.worker.Worker._poll_iteration", AsyncMock())

    async def _zcount_disables_picking(*_args, **_kwargs):
        worker.allow_pick_jobs = False
        return 0

    redis.zcount.side_effect = _zcount_disables_picking
    worker._admit_one = AsyncMock(return_value=True)
    await worker._poll_iteration()
    worker._admit_one.assert_not_awaited()

    await worker.start_jobs([b"run-1"])
    base_start.assert_not_awaited()

    worker.allow_pick_jobs = True
    worker.memory_available = lambda: False

    async def _zmscore_disables_picking(*_args, **_kwargs):
        worker.allow_pick_jobs = False
        return [1.0]

    redis.zmscore.side_effect = _zmscore_disables_picking
    await worker.start_jobs([b"run-1"])
    base_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_run_handles_in_progress_without_queue_and_consumes_cancelled_abort_error() -> None:
    pool = WorkerPool(
        max_concurrent=1,
        max_browsers=1,
        memory_limit_mb=0,
        redis_settings=RedisSettings(host="localhost"),
        queue_name="test-q",
        cancellation_grace_seconds=1.0,
    )
    # In-progress with queue_name=None (all queue zscores are None).
    pipeline = MagicMock(
        execute=AsyncMock(
            side_effect=[
                [0, 1, 1, None, None, None, None],
                [1, 0, 0, None, None, None, None],
            ]
        )
    )
    redis = MagicMock()
    redis.pipeline.return_value.__aenter__ = AsyncMock(return_value=pipeline)
    redis.pipeline.return_value.__aexit__ = AsyncMock(return_value=None)
    pool._redis = redis

    with patch("scrapeyard.queue.pool.Job", return_value=MagicMock(abort=AsyncMock(return_value=True))):
        res = await pool.cancel_run("run-inprog")
    assert res.outcome is QueueCancellationOutcome.in_progress_cancelled

    # Now verify cancel_task_nowait consumes a late exception when cancel_run is cancelled.
    loop = asyncio.get_running_loop()
    unhandled: list[str] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx["message"]))
    pipeline.execute = AsyncMock(return_value=[0, 1, 1, 1.0, None, None, None])
    started = asyncio.Event()

    async def _abort_raises_on_cancel(**_kwargs) -> bool:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ConnectionError("redis gone") from None
        return False

    try:
        with patch("scrapeyard.queue.pool.Job", return_value=MagicMock(abort=_abort_raises_on_cancel)):
            task = asyncio.create_task(pool.cancel_run("run-cancel"))
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)


# ---------------------------------------------------------------------------
# BUG-6, BUG-7, ACC-5, DEAD-3, DEAD-4: Worker & Recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_budget_exhaustion_ownership_loss_at_error_flush_sets_ignored_metric() -> None:
    job_store = AsyncMock()
    job_store.get_job.return_value = make_job(current_run_id="run-1")
    job_store.claim_run.return_value = True
    job_store.get_job_run.return_value = None
    checks = 0

    async def _run_is_active(*_args) -> bool:
        nonlocal checks
        checks += 1
        # Allow before_targets + before_target_fetch + before_budget_failure_persistence,
        # then lose ownership right at before_budget_error_flush.
        return checks < 4

    job_store.run_is_active.side_effect = _run_is_active
    result_store = AsyncMock()
    result_store.delete_result.return_value = False
    error_store = AsyncMock()

    async def _exceed(*_args, budget, **_kwargs):
        budget.reserve_extracted_records(1000)
        raise AssertionError("unreachable")

    cfg = make_config_mock()
    with (
        patch("scrapeyard.queue.worker.load_config", return_value=cfg),
        patch("scrapeyard.queue.worker.scrape_target", side_effect=_exceed),
        patch("scrapeyard.queue.worker.get_settings", return_value=make_settings_mock()),
        patch("scrapeyard.queue.worker.observe_run") as observe_run,
    ):
        await scrape_task(
            "job-1",
            "yaml",
            run_id="run-1",
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
        )

    error_store.log_error.assert_not_awaited()
    result_store.save_result.assert_not_awaited()
    job_store.finalize_owned_run.assert_not_awaited()
    assert observe_run.call_args.kwargs["status"] == "ignored"


@pytest.mark.asyncio
async def test_handle_worker_cancellation_completes_recovery_under_repeated_cancels() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    job_store = AsyncMock()
    job_store.run_is_active.return_value = True
    job_store.get_job_run.return_value = None

    async def _slow_fail(*_args, **_kwargs) -> None:
        started.set()
        await release.wait()
        finished.set()

    job_store.fail_owned_run.side_effect = _slow_fail
    result_store = AsyncMock()
    result_store.delete_result.return_value = False
    error_store = AsyncMock()
    error_store.count_errors_for_run.return_value = 0

    task = asyncio.create_task(
        handle_worker_cancellation(
            job_id="job-1",
            run_id="run-1",
            context=None,
            heartbeat=None,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            webhook_dispatcher=None,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not finished.is_set()

    release.set()
    should_reraise = await task
    assert should_reraise is True
    assert finished.is_set()


@pytest.mark.asyncio
async def test_cancellation_in_dispatch_webhook_preserves_committed_metric_status() -> None:
    job_store = AsyncMock()
    job_store.get_job.return_value = make_job(current_run_id="run-1")
    job_store.claim_run.return_value = True
    job_store.run_is_active.return_value = False
    job_store.get_job_run.return_value = JobRun(
        run_id="run-1",
        job_id="job-1",
        status=JobStatus.complete,
        trigger="adhoc",
        config_hash="h",
    )
    result_store = AsyncMock()
    result_store.save_result.return_value = SaveResultMeta(
        run_id="run-1", file_path="/tmp/r", record_count=1, serialized_bytes=64
    )
    error_store = AsyncMock()
    error_store.count_errors_for_run.return_value = 0
    cfg = make_config_mock()
    cfg.webhook = WebhookConfig(url="https://hooks.example.com/cb")
    notifier = AsyncMock()
    notifier.notify.side_effect = asyncio.CancelledError

    with (
        patch("scrapeyard.queue.worker.load_config", return_value=cfg),
        patch(
            "scrapeyard.queue.worker.scrape_target",
            new=AsyncMock(return_value=TargetResult(url="https://example.com", status="success", data=[{"a": 1}])),
        ),
        patch("scrapeyard.queue.worker.get_settings", return_value=make_settings_mock()),
        patch("scrapeyard.queue.worker.observe_run") as observe_run,
    ):
        # Allow checkpoints before finalization, then cancelled at webhook notify.
        job_store.run_is_active.side_effect = [True, True, True, True, True, True, False]
        with pytest.raises(asyncio.CancelledError):
            await scrape_task(
                "job-1",
                "yaml",
                run_id="run-1",
                job_store=job_store,
                result_store=result_store,
                error_store=error_store,
                circuit_breaker=MagicMock(),
                rate_limiter=LocalDomainRateLimiter(),
                webhook_dispatcher=notifier,
            )

    assert observe_run.call_args.kwargs["status"] == "complete"
    assert worker_module.__all__ == ["scrape_task"]
    assert not hasattr(worker_module, "TargetProcessingContext")
    assert not hasattr(worker_module, "OwnerFinalization")
    assert "all_errors" not in {f.name for f in dataclasses.fields(PersistedJobResult)}


# ---------------------------------------------------------------------------
# BUG-8, ACC-6, PERF-4: worker_targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_all_targets_closes_browser_pool_under_repeated_cancels() -> None:
    started = asyncio.Event()
    allow_target_exit = asyncio.Event()
    pool_closed = asyncio.Event()

    async def _slow_cancel_scrape(*_args, **_kwargs) -> TargetResult:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await allow_target_exit.wait()
            raise
        raise AssertionError("unreachable")

    async def _aclose(_self) -> None:
        pool_closed.set()

    target = MagicMock(url="https://shop.example/a", fetcher=FetcherType.dynamic, proxy=None)
    cfg = make_config_mock(targets=[target])
    cfg.execution.reuse_browser = True
    cfg.execution.concurrency = 1
    job_store = AsyncMock()
    job_store.get_job.return_value = make_job(current_run_id="run-1")
    job_store.claim_run.return_value = True
    job_store.run_is_active.return_value = False
    job_store.get_job_run.return_value = None
    job_store.run_is_active.side_effect = [True, True, False]

    with (
        patch.object(BrowserPool, "aclose", _aclose),
        patch("scrapeyard.queue.worker.load_config", return_value=cfg),
        patch("scrapeyard.queue.worker.scrape_target", side_effect=_slow_cancel_scrape),
        patch("scrapeyard.queue.worker.get_settings", return_value=make_settings_mock()),
    ):
        task = asyncio.create_task(
            scrape_task(
                "job-1",
                "yaml",
                run_id="run-1",
                job_store=job_store,
                result_store=AsyncMock(),
                error_store=AsyncMock(),
                circuit_breaker=MagicMock(),
                rate_limiter=LocalDomainRateLimiter(),
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        # Second cancel hits during gather cleanup — browser_pool.aclose must still run!
        task.cancel()
        await asyncio.sleep(0)
        allow_target_exit.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert pool_closed.is_set()


@pytest.mark.asyncio
async def test_denied_host_skips_delay_between_and_self_imposed_skips_post_target_delay() -> None:
    targets = [
        MagicMock(url="https://shop.example/1", fetcher=FetcherType.basic, proxy=None),
        MagicMock(url="https://shop.example/2", fetcher=FetcherType.basic, proxy=None),
        MagicMock(url="https://other.example/3", fetcher=FetcherType.basic, proxy=None),
        MagicMock(url="https://third.example/4", fetcher=FetcherType.basic, proxy=None),
    ]
    cfg = make_config_mock(targets=targets)
    cfg.execution.concurrency = 1
    cfg.execution.delay_between = 5.0
    cfg.execution.post_target_delay = 7.0
    budget = make_budget(max_duration_seconds=60)
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    budget.sleep = AsyncMock(side_effect=_sleep)
    clock = [0.0]
    results_by_url = {
        "https://shop.example/1": TargetResult(
            url="https://shop.example/1", status=TargetStatus.failed, http_status=403, errors=["403"]
        ),
        "https://other.example/3": TargetResult(
            url="https://other.example/3",
            status=TargetStatus.failed,
            error_type=ErrorType.domain_cooldown,
            errors=["cooldown"],
        ),
        "https://third.example/4": TargetResult(
            url="https://third.example/4", status=TargetStatus.success, data=[{"ok": 1}]
        ),
    }
    observed_calls: list[tuple[str, str]] = []

    async def _scrape(target, *_args, **_kwargs) -> TargetResult:
        return results_by_url[target.url]

    with (
        patch.object(RunBudget, "from_settings", return_value=budget),
        patch("scrapeyard.queue.worker.time", SimpleNamespace(monotonic=lambda: clock[0])),
        patch(
            "scrapeyard.queue.worker_targets.observe_target",
            side_effect=lambda **kw: observed_calls.append((kw["status"], kw["fetcher"])),
        ),
    ):
        outcome = await run_scrape_task(cfg, _scrape, job_id="job-pacing")

    # Target 1 (403 denied): no post_target_delay (7.0).
    # Target 2 (same denied host): returned before delay_between (no 5.0 sleep) and no post_target_delay!
    # Target 3 (other.example, domain_cooldown): pays delay_between (5.0), skips post_target_delay (7.0)!
    # Target 4 (third.example): pays delay_between (5.0), last target so no post_target_delay.
    assert sleeps == [5.0, 5.0]
    # ACC-6: monotonic() == 0.0 still records observe_target for all 3 attempted targets!
    assert len(observed_calls) == 3
    assert "Not attempted: an earlier target on this host was denied or challenged" in (
        outcome.saved_artifact["targets"][1]["error_detail"]
    )


# ---------------------------------------------------------------------------
# ACC-2 & ACC-3: validation_policy & error_records
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [OnEmptyAction.skip, OnEmptyAction.fail])
async def test_validation_skip_and_fail_preserve_errors_pagination_and_recorded_at(
    action: OnEmptyAction,
) -> None:
    target = make_target("https://example.com")
    original = TargetResult(
        url=target.url,
        status=TargetStatus.success,
        data=[],
        errors=["page 2 partial warning"],
        pages_scraped=2,
        pagination_stop_reason="max_pages",
        recorded_at="2026-07-10T12:00:00+00:00",
    )
    validator = MagicMock()
    validator.validate.return_value = MagicMock(
        passed=False,
        action=action,
        message="expected at least 1 results, got 0",
    )
    recorder = TargetErrorRecorder(
        job_id="job-1",
        run_id="run-1",
        project="test",
        pending_errors=[],
        circuit_breaker=CircuitBreaker(3, 300),
    )
    config = MagicMock(project="test", retry=MagicMock())
    config.execution.domain_rate_limit = 0

    validated = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=original,
        config=config,
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir=None,
        recorder=recorder,
        rate_limiter=AsyncMock(),
        validator=validator,
        scrape=AsyncMock(),
    )

    assert validated.errors == [
        "page 2 partial warning",
        "expected at least 1 results, got 0",
    ]
    assert validated.pagination_stop_reason == "max_pages"
    assert validated.recorded_at == "2026-07-10T12:00:00+00:00"


@pytest.mark.asyncio
async def test_validation_retry_self_imposed_failure_uses_uncounted_attempt_2() -> None:
    target = make_target("https://example.com")
    first = TargetResult(url=target.url, status=TargetStatus.success, data=[])
    retry_self_imposed = TargetResult(
        url=target.url,
        status=TargetStatus.failed,
        error_type=ErrorType.domain_daily_limit,
        errors=["daily page limit reached"],
    )
    validator = MagicMock()
    validator.validate.return_value = MagicMock(
        passed=False,
        action=OnEmptyAction.retry,
        message="expected at least 1 results, got 0",
    )
    pending_errors = []
    breaker = MagicMock()
    recorder = TargetErrorRecorder(
        job_id="job-1",
        run_id="run-1",
        project="test",
        pending_errors=pending_errors,
        circuit_breaker=breaker,
    )
    config = MagicMock(project="test", retry=MagicMock())
    config.execution.domain_rate_limit = 0

    validated = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=first,
        config=config,
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir=None,
        recorder=recorder,
        rate_limiter=AsyncMock(),
        validator=validator,
        scrape=AsyncMock(return_value=retry_self_imposed),
    )

    assert validated is retry_self_imposed
    assert len(pending_errors) == 2
    assert pending_errors[1].attempt == 2
    assert pending_errors[1].action_taken is ActionTaken.skip
    assert pending_errors[1].error_type is ErrorType.domain_daily_limit
    breaker.record_failure.assert_not_called()


# ---------------------------------------------------------------------------
# PERF-2: worker_output batched reservation
# ---------------------------------------------------------------------------


def test_merge_output_batches_budget_reservations_with_exact_totals() -> None:
    config = ScrapeConfig.model_validate(
        {
            "project": "test",
            "name": "job",
            "output": {"group_by": GroupBy.merge.value},
            "target": {
                "url": "https://shop.example/items",
                "selectors": {"sku": ".sku"},
            },
        }
    )
    config._resolved_secret_values = ("shop",)
    records = [{"sku": f"s-{i}"} for i in range(600)]
    result = TargetResult(url="https://shop.example/items", status=TargetStatus.success, data=records)

    budget = make_budget(max_serialized_result_bytes=10_000_000, max_extracted_records=10_000)
    reserve_calls = 0
    real_reserve = budget.reserve_estimated_result_bytes

    def _counting_reserve(amount: int) -> None:
        nonlocal reserve_calls
        reserve_calls += 1
        real_reserve(amount)

    budget.reserve_estimated_result_bytes = _counting_reserve  # type: ignore[method-assign]
    output = materialize_output_artifact(
        config,
        [result],
        "job-1",
        JobStatus.complete,
        [],
        publish_results=True,
        budget=budget,
    )

    assert len(output["results"]) == 600
    assert output["results"][0]["_source"] == "<redacted>.example"
    # 600 records across 256-record chunks = 3 merge calls + 1 source-growth call + metadata calls (<< 600).
    assert reserve_calls < 20

    # Verify OOM protection still triggers BudgetExceeded when limit is tight.
    tight = make_budget(max_serialized_result_bytes=4096, max_extracted_records=10_000)
    with pytest.raises(BudgetExceeded) as exc_info:
        format_output(
            config,
            [TargetResult(url="https://shop.example/items", status=TargetStatus.success, data=[{"sku": "x"} for _ in range(500)])],
            "job-1",
            JobStatus.complete,
            [],
            budget=tight,
        )
    assert exc_info.value.limit_name is BudgetLimitName.serialized_result_bytes


# ---------------------------------------------------------------------------
# DEAD-2: BrowserExecutionLimiter
# ---------------------------------------------------------------------------


def test_browser_limiter_removes_unused_max_concurrent_property() -> None:
    limiter = BrowserExecutionLimiter(2)
    assert not hasattr(limiter, "max_concurrent")
    assert limiter.active == 0


# ---------------------------------------------------------------------------
# PERF-3: queue/memory.py
# ---------------------------------------------------------------------------


def test_cgroup_memory_skips_usage_and_stat_reads_for_unlimited_ancestors(tmp_path: Path) -> None:
    mib = 1024**2
    proc = tmp_path / "proc" / "self"
    proc.mkdir(parents=True)
    root = tmp_path / "cgroup"
    leaf = root / "service"
    leaf.mkdir(parents=True)
    (proc / "cgroup").write_text("0::/service\n")
    (proc / "mountinfo").write_text(f"1 0 0:1 / {root} rw - cgroup2 cgroup rw\n")
    (leaf / "memory.max").write_text("max")
    (leaf / "memory.current").write_text(str(600 * mib))
    (leaf / "memory.stat").write_text(f"anon {200 * mib}\ninactive_file {400 * mib}\n")
    # Ancestor is unlimited ("max") and deliberately has NO memory.current or memory.stat.
    (root / "memory.max").write_text("max")

    read_paths: list[Path] = []
    real_read_text = Path.read_text

    def _spy_read_text(self: Path, *args, **kwargs) -> str:
        read_paths.append(self)
        return real_read_text(self, *args, **kwargs)

    # First call discovers directories; second call should only read leaf + ancestor limit.
    assert memory_headroom_mb(1024, proc) == 824
    with patch.object(Path, "read_text", _spy_read_text):
        assert memory_headroom_mb(1024, proc) == 824

    assert (root / "memory.current") not in read_paths
    assert (root / "memory.stat") not in read_paths
    assert (root / "memory.max") in read_paths


# ---------------------------------------------------------------------------
# ACC-4: common/crontab.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("1/2", "mon,wed,fri"),
        ("0/2", "sun,tue,thu,sat"),
        ("7/2", "sun,tue,thu,sat"),
        ("mon/2", "mon,wed,fri"),
        ("5/2", "fri"),
        ("7", "sun"),
        ("sat-sun", "sun,sat"),
        ("1-7/2", "sun,mon,wed,fri"),
    ],
)
def test_standard_day_of_week_step_does_not_wrap_to_sunday(expr: str, expected: str) -> None:
    assert standard_day_of_week(expr) == expected


# ---------------------------------------------------------------------------
# PERF-1: common/json_encoding.py
# ---------------------------------------------------------------------------


def test_compact_json_size_is_byte_exact_across_batched_and_nested_structures() -> None:
    large_records = [
        {
            "sku": f"SKU-{i}",
            "name": "ünïcödé 😀 \"quoted\" \\slash",
            "tags": ["a", "b"],
            "price": i * 1.25,
            "nested": {"k": i},
        }
        for i in range(650)
    ]
    samples = [
        {"sku": "1", "tags": ["a", "b"]},
        {"status": "complete", "results": large_records},
        {"status": "complete", "results": {"shop.example": {"data": large_records}}},
        {"results": ["x" * 20_000, *range(400), "é" * 25_000, {"a": 1}]},
        {"results": list(range(300)), 1: "int-key", None: "none-key"},
        {"wide": {f"k{i}": i for i in range(50)}},
    ]
    for sample in samples:
        assert compact_json_size(sample) == len(compact_json_bytes(sample))


# ---------------------------------------------------------------------------
# PERF-5: common/settings.py
# ---------------------------------------------------------------------------


def test_parsed_secret_reference_allowlist_caches_and_invalidates_on_mutation() -> None:
    settings = ServiceSettings(
        secret_reference_allowlist='{"catalog":["SCRAPEYARD_SECRET_A"]}'
    )
    with patch("scrapeyard.common.settings.json.loads", wraps=json.loads) as spy_loads:
        first = settings.parsed_secret_reference_allowlist()
        second = settings.parsed_secret_reference_allowlist()
        assert first == {"catalog": frozenset({"SCRAPEYARD_SECRET_A"})}
        assert second is first
        # Already cached during model_validator; zero additional json.loads calls!
        spy_loads.assert_not_called()

        settings.secret_reference_allowlist = '{"catalog":["SCRAPEYARD_SECRET_B"]}'
        updated = settings.parsed_secret_reference_allowlist()
        assert updated == {"catalog": frozenset({"SCRAPEYARD_SECRET_B"})}
        spy_loads.assert_called_once()
