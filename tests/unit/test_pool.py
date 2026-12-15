"""Tests for scrapeyard.queue.pool lifecycle and public behavior."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from arq.connections import RedisSettings
from arq.jobs import deserialize_job

from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.models.job import Job, JobStatus
from scrapeyard.queue.browser_limiter import BrowserExecutionLimiter
from scrapeyard.queue.cancellation import QueueCancellationOutcome
from scrapeyard.queue.pool import (
    QueueDeliveryState,
    WorkerPollStalled,
    WorkerPool,
)
from scrapeyard.queue.priority import WeightedPriorityPolicy
from scrapeyard.queue.worker import scrape_task
from scrapeyard.storage.database import init_db
from scrapeyard.storage.job_store import SQLiteJobStore
from tests.unit.worker_helpers import SIMPLE_YAML, make_config_mock, make_settings_mock


def _make_pool(**overrides: Any) -> WorkerPool:
    defaults: dict[str, Any] = {
        "max_concurrent": 4,
        "max_browsers": 2,
        "memory_limit_mb": 0,
        "redis_settings": RedisSettings(host="localhost"),
        "queue_name": "test-queue",
    }
    defaults.update(overrides)
    return WorkerPool(**defaults)


def _attach_worker(
    pool: WorkerPool,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tasks: dict[str, asyncio.Task[Any]] | None = None,
    runner_task: asyncio.Task[Any] | None = None,
    main_task: asyncio.Task[Any] | None = None,
    grace_seconds: float = 1.0,
    redis: Any = None,
) -> tuple[SimpleNamespace, list[bool]]:
    closed: list[bool] = []

    async def _close() -> None:
        closed.append(True)

    worker = SimpleNamespace(
        allow_pick_jobs=True,
        tasks={} if tasks is None else tasks,
        main_task=main_task,
        close=_close,
    )
    pool._started = True
    pool._worker = worker
    if redis is not None:
        pool._redis = redis
    pool._runner_task = (
        asyncio.create_task(asyncio.sleep(0)) if runner_task is None else runner_task
    )
    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: MagicMock(workers_shutdown_grace_seconds=grace_seconds),
    )
    return worker, closed


@pytest.mark.asyncio
async def test_ping_requires_started_redis_pool():
    pool = _make_pool()

    with pytest.raises(RuntimeError, match="redis pool not connected"):
        await pool.ping()


def _select_available(
    policy: WeightedPriorityPolicy,
    available: set[str],
) -> str:
    selected = next(
        priority
        for priority in policy.selection_order()
        if priority in available
    )
    policy.admitted()
    return selected


def test_weighted_policy_gives_normal_and_low_bounded_fair_turns():
    policy = WeightedPriorityPolicy()

    selected = [
        _select_available(policy, {"high", "normal", "low"})
        for _ in range(14)
    ]

    assert selected == [
        "high", "high", "high", "high", "normal", "normal", "low",
        "high", "high", "high", "high", "normal", "normal", "low",
    ]


def test_later_high_overtakes_waiting_normal_and_low_after_current_admission():
    policy = WeightedPriorityPolicy()
    assert _select_available(policy, {"normal", "low"}) == "normal"

    assert _select_available(policy, {"high", "normal", "low"}) == "high"


def test_weighted_policy_is_work_conserving_when_preferred_queue_is_empty():
    policy = WeightedPriorityPolicy()

    assert _select_available(policy, {"low"}) == "low"
    assert _select_available(policy, {"normal"}) == "normal"


@pytest.mark.asyncio
async def test_queue_depths_reports_only_priority_intake_members():
    pool = _make_pool()
    redis = MagicMock()
    pipeline = MagicMock(execute=AsyncMock(return_value=[2, 3, 5]))
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pool._redis = redis

    assert await pool.queue_depths() == {"high": 2, "normal": 3, "low": 5}
    assert [call.args[0] for call in pipeline.zcard.call_args_list] == [
        "test-queue:priority:high",
        "test-queue:priority:normal",
        "test-queue:priority:low",
    ]


@pytest.mark.asyncio
async def test_queue_operational_snapshot_is_constant_cost_and_reports_oldest_age(
    monkeypatch,
):
    pool = _make_pool()
    redis = MagicMock()
    pipeline = MagicMock(
        execute=AsyncMock(
            return_value=[
                2,
                [(b"old-high", 99_000.0)],
                0,
                [],
                1,
                [(b"future-low", 101_000.0)],
            ]
        )
    )
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pool._redis = redis
    monkeypatch.setattr("scrapeyard.queue.pool.timestamp_ms", lambda: 100_000)

    snapshot = await pool.queue_operational_snapshot()

    assert snapshot == {
        "high": (2, 1.0),
        "normal": (0, 0.0),
        "low": (1, 0.0),
    }
    assert pipeline.zcard.call_count == 3
    assert pipeline.zrange.call_count == 3


def test_worker_background_health_detects_stopped_runner():
    pool = _make_pool()
    pool._started = True
    pool._runner_task = MagicMock(
        done=MagicMock(return_value=True),
        cancelled=MagicMock(return_value=False),
        exception=MagicMock(return_value=RuntimeError("secret")),
    )

    assert pool.background_ok is False
    assert pool.background_detail == "worker runner task failed: RuntimeError"


async def _make_started_worker(
    monkeypatch: pytest.MonkeyPatch,
    *,
    redis: Any,
    max_jobs: int = 4,
    memory_available: Any = None,
) -> Any:
    """Create the embedded priority worker via WorkerPool.start() without starting background loops."""
    redis.zrange = AsyncMock(return_value=[])
    pool = _make_pool(max_concurrent=max_jobs)

    def _discard_task(coro, *_args, **_kwargs):
        close = getattr(coro, "close", None)
        if callable(close):
            close()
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
    if memory_available is not None:
        worker.memory_available = memory_available
    return worker


def _stub_redis_delivery(
    pool: WorkerPool,
    *states: tuple[QueueDeliveryState, str | None] | QueueDeliveryState,
) -> AsyncMock:
    """Configure pool._redis pipeline replies so WorkerPool inspects exact delivery states."""
    replies: list[list[Any]] = []
    for entry in states:
        if isinstance(entry, tuple):
            state, queue_name = entry
        else:
            state, queue_name = entry, None
        scores = [
            (
                9_999_999_999_999.0
                if state is QueueDeliveryState.deferred
                else 1.0
            )
            if q == queue_name
            else None
            for q in pool._known_queues
        ]
        if state is QueueDeliveryState.complete:
            replies.append([1, 0, 0, *[None for _ in pool._known_queues]])
        elif state is QueueDeliveryState.missing:
            replies.append([0, 0, 0, *[None for _ in pool._known_queues]])
        elif state is QueueDeliveryState.in_progress:
            replies.append([0, 1, 1, *scores])
        else:
            replies.append([0, 0, 1, *scores])

    pipeline = MagicMock()
    pipeline.exists = MagicMock()
    pipeline.zscore = MagicMock()
    if len(replies) == 1:
        pipeline.execute = AsyncMock(return_value=replies[0])
    else:
        pipeline.execute = AsyncMock(side_effect=replies)
    redis = MagicMock()
    redis.pipeline.return_value.__aenter__ = AsyncMock(return_value=pipeline)
    redis.pipeline.return_value.__aexit__ = AsyncMock(return_value=None)
    redis.eval = AsyncMock(return_value=1)
    pool._redis = redis
    return pipeline.execute


@pytest.mark.asyncio
async def test_priority_worker_refills_slot_without_double_counting_active_jobs(
    monkeypatch,
) -> None:
    redis = MagicMock()
    redis.zcount = AsyncMock(return_value=3)
    worker = await _make_started_worker(
        monkeypatch, redis=redis, max_jobs=4, memory_available=lambda: True
    )
    worker.job_counter = 3
    worker._admit_one = AsyncMock(return_value=True)
    base_poll = AsyncMock()
    monkeypatch.setattr("scrapeyard.queue.pool.timestamp_ms", lambda: 123_456)
    monkeypatch.setattr("arq.worker.Worker._poll_iteration", base_poll)

    await worker._poll_iteration()

    redis.zcount.assert_awaited_once_with(
        "test-queue",
        min=float("-inf"),
        max=123_456,
    )
    worker._admit_one.assert_awaited_once_with()
    base_poll.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_priority_worker_shutdown_uses_warning_clean_redis_close(monkeypatch) -> None:
    redis = MagicMock()
    redis.delete = AsyncMock()
    redis.aclose = AsyncMock()
    redis.close = MagicMock()
    shutdown = AsyncMock()
    task = asyncio.create_task(asyncio.sleep(0))
    worker = await _make_started_worker(monkeypatch, redis=redis)
    worker._handle_signals = True
    worker.tasks = {"job": task}
    worker.health_check_key = "arq:health:test"
    worker.on_shutdown = shutdown
    worker.ctx = {"worker": "test"}

    await worker.close()

    assert task.done()
    redis.delete.assert_awaited_once_with("arq:health:test")
    shutdown.assert_awaited_once_with(worker.ctx)
    redis.aclose.assert_awaited_once_with(close_connection_pool=True)
    redis.close.assert_not_called()
    assert worker._pool is None


async def test_memory_pressure_defers_worker_starts_but_keeps_maintenance(monkeypatch):
    redis = MagicMock(zmscore=AsyncMock(return_value=[None]))
    worker = await _make_started_worker(
        monkeypatch, redis=redis, max_jobs=4, memory_available=lambda: False
    )
    worker.job_counter = 0
    worker.tasks = {}
    worker._admit_one = AsyncMock()
    base_poll, base_start = AsyncMock(), AsyncMock()
    monkeypatch.setattr("arq.worker.Worker._poll_iteration", base_poll)
    monkeypatch.setattr("arq.worker.Worker.start_jobs", base_start)
    await worker._poll_iteration()
    base_poll.assert_awaited_once()
    worker._admit_one.assert_not_awaited()
    await worker.start_jobs([b"accepted-run"])
    base_start.assert_not_awaited()
    assert worker.allow_pick_jobs
    worker.memory_available = lambda: True
    await worker.start_jobs([b"accepted-run"])
    base_start.assert_awaited_once_with([b"accepted-run"])


def _deferrals() -> float:
    from scrapeyard.runtime.metrics import MEMORY_DEFERRALS

    return MEMORY_DEFERRALS.labels("worker")._value.get()


async def _poll_worker(
    monkeypatch: pytest.MonkeyPatch,
    *,
    job_counter: int,
    memory_available: MagicMock,
) -> Any:
    redis = MagicMock(zcount=AsyncMock(return_value=0), zmscore=AsyncMock(return_value=[None]))
    worker = await _make_started_worker(
        monkeypatch, redis=redis, max_jobs=2, memory_available=memory_available
    )
    worker.job_counter = job_counter
    worker.tasks = {}
    worker._admit_one = AsyncMock(return_value=False)
    return worker


async def test_full_worker_neither_samples_memory_nor_counts_a_deferral(monkeypatch):
    memory_available = MagicMock(return_value=False)
    worker = await _poll_worker(monkeypatch, job_counter=2, memory_available=memory_available)
    monkeypatch.setattr("arq.worker.Worker._poll_iteration", AsyncMock())
    before = _deferrals()

    await worker._poll_iteration()

    memory_available.assert_not_called()
    assert _deferrals() == before


async def test_memory_is_sampled_and_deferral_counted_once_per_poll(monkeypatch):
    memory_available = MagicMock(return_value=False)
    worker = await _poll_worker(monkeypatch, job_counter=0, memory_available=memory_available)
    base_start = AsyncMock()

    async def _base_poll(self):
        # arq starts the ready execution-queue members inside the same poll.
        await self.start_jobs([b"admitted-run"])

    monkeypatch.setattr("arq.worker.Worker._poll_iteration", _base_poll)
    monkeypatch.setattr("arq.worker.Worker.start_jobs", base_start)
    before = _deferrals()

    await worker._poll_iteration()
    await worker._poll_iteration()

    assert memory_available.call_count == 2
    assert _deferrals() == before + 2
    worker._admit_one.assert_not_awaited()
    base_start.assert_not_awaited()


async def test_start_jobs_skips_runs_this_worker_is_already_running(monkeypatch):
    memory_available = MagicMock(return_value=True)
    worker = await _poll_worker(monkeypatch, job_counter=1, memory_available=memory_available)
    running = asyncio.get_running_loop().create_future()
    finished = asyncio.get_running_loop().create_future()
    finished.set_result(None)
    worker.tasks = {"running-run": running, "finished-run": finished}
    base_start = AsyncMock()
    monkeypatch.setattr("arq.worker.Worker.start_jobs", base_start)

    await worker.start_jobs([b"running-run"])
    await worker.start_jobs([b"running-run", b"finished-run", b"new-run"])

    assert base_start.await_args_list[0].args == ([],)
    assert base_start.await_args_list[1].args == ([b"finished-run", b"new-run"],)
    # Only the call that had a run to start checked memory.
    memory_available.assert_called_once_with()
    running.cancel()


async def test_successful_poll_records_the_worker_last_success(monkeypatch):
    from scrapeyard.runtime.metrics import LAST_SUCCESS

    worker = await _poll_worker(
        monkeypatch, job_counter=2, memory_available=MagicMock(return_value=True)
    )
    monkeypatch.setattr("arq.worker.Worker._poll_iteration", AsyncMock())
    LAST_SUCCESS.labels("worker").set(0)

    await worker._poll_iteration()

    assert LAST_SUCCESS.labels("worker")._value.get() >= time.time() - 60
    LAST_SUCCESS.labels("worker").set(0)
    monkeypatch.setattr(
        "arq.worker.Worker._poll_iteration", AsyncMock(side_effect=RuntimeError("redis down"))
    )
    with pytest.raises(RuntimeError):
        await worker._poll_iteration()
    assert LAST_SUCCESS.labels("worker")._value.get() == 0


@pytest.mark.asyncio
async def test_start_initializes_redis_and_worker_once(monkeypatch):
    pool = _make_pool(job_timeout_seconds=37.5)
    fake_redis = MagicMock()
    # A delivery a previous process left in progress is released at start.
    fake_redis.zrange = AsyncMock(return_value=[b"run-left-running"])
    fake_redis.delete = AsyncMock(return_value=1)
    fake_worker = MagicMock()
    fake_worker.async_run = AsyncMock()
    wait_for_timeouts: list[float] = []

    async def _wait_for(awaitable, *, timeout):
        wait_for_timeouts.append(timeout)
        return await awaitable

    def _create_task(coro, *_args, **_kwargs):
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return MagicMock()

    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: SimpleNamespace(workers_redis_connect_timeout_seconds=7.0),
    )
    monkeypatch.setattr("scrapeyard.queue.pool.asyncio.wait_for", _wait_for)

    with (
        patch("scrapeyard.queue.pool.create_pool", new=AsyncMock(return_value=fake_redis)) as create_pool_mock,
        patch("scrapeyard.queue.pool._PriorityWorker", return_value=fake_worker) as worker_cls,
        patch("scrapeyard.queue.pool.asyncio.create_task", side_effect=_create_task) as create_task_mock,
    ):
        await pool.start()
        await pool.start()

    create_pool_mock.assert_awaited_once()
    worker_cls.assert_called_once()
    assert worker_cls.call_args.kwargs["allow_abort_jobs"] is True
    assert worker_cls.call_args.kwargs["job_timeout"] == 37.5
    assert worker_cls.call_args.kwargs["priority_queues"] == {
        "high": "test-queue:priority:high",
        "normal": "test-queue:priority:normal",
        "low": "test-queue:priority:low",
    }
    assert [call.kwargs["name"] for call in create_task_mock.call_args_list] == [
        "scrapeyard-arq-worker",
        "scrapeyard-arq-poll-watchdog",
    ]
    assert wait_for_timeouts == [7.0]
    assert pool.redis is fake_redis
    fake_redis.zrange.assert_awaited_once_with("test-queue", 0, -1)
    fake_redis.delete.assert_awaited_once_with("arq:in-progress:run-left-running")


@pytest.mark.asyncio
async def test_start_raises_clear_error_on_redis_connect_timeout(monkeypatch, caplog):
    pool = _make_pool(queue_name="critical-queue")

    async def _timeout(awaitable, *, timeout):
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise TimeoutError

    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: SimpleNamespace(workers_redis_connect_timeout_seconds=2.5),
    )
    monkeypatch.setattr("scrapeyard.queue.pool.asyncio.wait_for", _timeout)
    caplog.set_level("ERROR", logger="scrapeyard.queue.pool")

    with (
        patch("scrapeyard.queue.pool.create_pool", new=AsyncMock(return_value=MagicMock())) as create_pool_mock,
        patch("scrapeyard.queue.pool.Worker") as worker_cls,
        patch("scrapeyard.queue.pool.asyncio.create_task") as create_task_mock,
    ):
        with pytest.raises(RuntimeError, match="Timed out connecting to Redis after 2.5s"):
            await pool.start()

    create_pool_mock.assert_called_once()
    worker_cls.assert_not_called()
    create_task_mock.assert_not_called()
    assert "Timed out connecting to Redis queue critical-queue after 2.5s" in caplog.text
    assert pool.redis is None
    assert pool._worker is None
    assert pool._started is False


@pytest.mark.asyncio
async def test_stop_raises_when_started_without_worker():
    pool = _make_pool()
    pool._started = True
    pool._worker = None

    with pytest.raises(RuntimeError, match="never started"):
        await pool.stop()


@pytest.mark.asyncio
async def test_stop_waits_for_pending_tasks_and_closes_worker(monkeypatch):
    pool = _make_pool()
    pending_task = asyncio.create_task(asyncio.sleep(0))
    worker, closed = _attach_worker(pool, monkeypatch, tasks={"one": pending_task})

    await pool.stop()

    assert worker.allow_pick_jobs is False
    assert len(closed) == 1
    assert pool.redis is None
    assert pool._worker is None
    assert pool._runner_task is None
    assert pool._started is False


@pytest.mark.asyncio
async def test_stop_succeeds_when_the_runner_fails_while_it_stops(monkeypatch, caplog):
    # Docker stops Redis and the application together at a reboot; the
    # runner can lose Redis while the stop is draining. It has ended either
    # way, and the instance guard must not be kept for it.
    pool = _make_pool()

    async def _runner() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ConnectionError("Connection closed by server.") from None

    runner_task = asyncio.create_task(_runner())
    await asyncio.sleep(0)
    _worker, closed = _attach_worker(
        pool, monkeypatch, runner_task=runner_task, main_task=runner_task
    )

    await pool.stop()

    assert closed == [True]
    assert pool.shutdown_pending is False
    assert "Embedded worker ended during shutdown: ConnectionError" in caplog.text


class _PollingWorker:
    """A runner that finishes a poll every 5 ms until it is told to hang.

    Each poll takes a few turns of the event loop after its wait, as a poll
    that reads Redis replies does.
    """

    def __init__(self, **_kwargs: Any) -> None:
        self.allow_pick_jobs = True
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.main_task: asyncio.Task[None] | None = None
        self.last_poll_at = time.monotonic()
        self.hung = False

    async def async_run(self) -> None:
        self.main_task = asyncio.current_task()
        while True:
            await asyncio.sleep(0.005)
            for _ in range(3):
                await asyncio.sleep(0)
            if not self.hung:
                self.last_poll_at = time.monotonic()

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_a_held_up_event_loop_is_not_a_stalled_poll_but_a_hung_runner_is(monkeypatch):
    pool = _make_pool(poll_stall_seconds=0.04)
    fake_redis = MagicMock()
    fake_redis.zrange = AsyncMock(return_value=[])
    exits: list[BaseException | None] = []
    exit_event = asyncio.Event()

    def _on_exit(exc: BaseException | None) -> None:
        exits.append(exc)
        exit_event.set()

    pool.on_runner_exit = _on_exit
    monkeypatch.setattr(
        "scrapeyard.queue.pool.get_settings",
        lambda: SimpleNamespace(workers_redis_connect_timeout_seconds=1.0),
    )
    with (
        patch("scrapeyard.queue.pool.create_pool", new=AsyncMock(return_value=fake_redis)),
        patch("scrapeyard.queue.pool._PriorityWorker", _PollingWorker),
    ):
        await pool.start()
    worker = pool._worker
    try:
        await asyncio.sleep(0.015)
        # Something holds the event loop for twice the bound; the
        # poll that was due finishes a few turns after it lets go.
        time.sleep(0.08)
        await asyncio.sleep(0.04)
        assert exits == []
        assert pool.background_ok is True

        worker.hung = True
        await asyncio.wait_for(exit_event.wait(), timeout=1.0)
        assert len(exits) == 1
        assert isinstance(exits[0], WorkerPollStalled)
        assert pool.background_ok is False
        assert pool.background_detail is not None
        assert "stalled" in pool.background_detail
    finally:
        await pool.stop(timeout=1)
    assert len(exits) == 1
    assert pool.shutdown_pending is False


@pytest.mark.asyncio
async def test_stop_cancels_pending_tasks_after_timeout(monkeypatch):
    pool = _make_pool()
    pending = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)
    _worker, closed = _attach_worker(
        pool, monkeypatch, tasks={"one": pending}, grace_seconds=0.001
    )

    await pool.stop()

    assert pending.cancelled()
    assert len(closed) == 1


@pytest.mark.asyncio
async def test_stop_keeps_part_of_the_grace_for_cancelled_jobs_to_finish(monkeypatch):
    loop = asyncio.get_running_loop()
    finalized = asyncio.Event()

    async def _job_with_slow_cancellation_handler() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Stands in for scrape_task's ownership check and crash
            # finalization, which take several database round trips.
            for _ in range(5):
                await asyncio.sleep(0.001)
            finalized.set()
            raise

    pending = asyncio.create_task(_job_with_slow_cancellation_handler())
    await asyncio.sleep(0)
    pool = _make_pool()
    _worker, closed = _attach_worker(
        pool, monkeypatch, tasks={"one": pending}, grace_seconds=0.08
    )
    started = loop.time()

    await pool.stop()

    assert loop.time() - started < 0.2
    assert finalized.is_set()
    assert pending.cancelled()
    assert len(closed) == 1
    assert pool.shutdown_pending is False


@pytest.mark.asyncio
async def test_stop_reports_active_job_that_resists_cancellation(monkeypatch):
    cancellation_requested = asyncio.Event()
    release = asyncio.Event()

    async def _resistant_job() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellation_requested.set()
            await release.wait()

    pending = asyncio.create_task(_resistant_job())
    await asyncio.sleep(0)
    pool = _make_pool()
    redis = MagicMock()
    worker, _closed = _attach_worker(
        pool, monkeypatch, tasks={"one": pending}, grace_seconds=0.001, redis=redis
    )

    with pytest.raises(asyncio.TimeoutError, match="active_jobs"):
        await pool.stop()

    await asyncio.wait_for(cancellation_requested.wait(), timeout=1)
    assert not pending.done()
    assert pool.shutdown_pending is True
    assert pool._started is True
    assert pool._worker is worker
    assert pool.redis is redis
    with pytest.raises(RuntimeError, match="shutdown is unresolved"):
        await pool.start()
    with pytest.raises(RuntimeError, match="shutdown is unresolved"):
        await pool.enqueue("job-2", run_id="run-2")

    release.set()
    await asyncio.wait_for(pending, timeout=1)
    await pool.stop(timeout=1)

    assert pool.shutdown_pending is False
    assert pool._started is False
    assert pool._worker is None
    assert pool.redis is None


@pytest.mark.asyncio
async def test_stop_cancellation_releases_active_browser_target(monkeypatch):
    browser_started = asyncio.Event()

    async def _task_handler(*_args, browser_limiter, **_kwargs) -> None:
        async with browser_limiter.slot():
            browser_started.set()
            await asyncio.Event().wait()

    pool = _make_pool(max_browsers=1, task_handler=_task_handler)
    job_task = asyncio.create_task(pool._run_job({}, "job-1", "run-1"))
    await asyncio.wait_for(browser_started.wait(), timeout=1)
    _attach_worker(pool, monkeypatch, tasks={"one": job_task}, grace_seconds=0.01)

    assert pool.active_browsers == 1
    await pool.stop()

    assert job_task.cancelled()
    assert pool.active_browsers == 0


@pytest.mark.asyncio
async def test_stop_during_a_run_fails_the_run_before_returning_within_grace(
    tmp_path,
    monkeypatch,
):
    await init_db(str(tmp_path / "db"))
    job_store = SQLiteJobStore()
    await job_store.save_job(
        Job(
            job_id="job-1",
            project="test",
            name="test-job",
            config_yaml=SIMPLE_YAML,
            current_run_id="run-1",
        )
    )
    error_store = AsyncMock()
    error_store.count_errors_for_run.return_value = 0
    result_store = AsyncMock()
    result_store.delete_result.return_value = False
    target_started = asyncio.Event()

    async def _scrape_until_cancelled(*_args, **_kwargs):
        target_started.set()
        await asyncio.Event().wait()

    async def _task_handler(
        job_id: str,
        *,
        run_id: str,
        trigger: str = "adhoc",
        browser_limiter: BrowserExecutionLimiter,
    ) -> None:
        await scrape_task(
            job_id,
            SIMPLE_YAML,
            run_id=run_id,
            trigger=trigger,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=MagicMock(),
            rate_limiter=LocalDomainRateLimiter(),
            browser_limiter=browser_limiter,
        )

    pool = _make_pool(max_concurrent=1, max_browsers=1, task_handler=_task_handler)
    grace_seconds = 2.0
    # Leave generous cancellation reserve (1.9s) and a short drain window (0.1s)
    # so SQLite failure finalization never flakes under parallel xdist load.
    monkeypatch.setattr("scrapeyard.queue.pool._CANCELLATION_RESERVE_FRACTION", 0.95)
    with (
        patch("scrapeyard.queue.worker.load_config", return_value=make_config_mock()),
        patch("scrapeyard.queue.worker.scrape_target", side_effect=_scrape_until_cancelled),
        patch("scrapeyard.queue.worker.get_settings", return_value=make_settings_mock()),
    ):
        job_task = asyncio.create_task(
            pool._run_job({}, "job-1", "run-1", run_id="run-1")
        )
        await asyncio.wait_for(target_started.wait(), timeout=5)
        running = await job_store.get_job_run("job-1", "run-1")
        assert running is not None
        assert running.status is JobStatus.running

        _attach_worker(
            pool, monkeypatch, tasks={"run-1": job_task}, grace_seconds=grace_seconds
        )
        loop = asyncio.get_running_loop()
        started = loop.time()

        await pool.stop()

        elapsed = loop.time() - started

    assert elapsed < grace_seconds
    assert job_task.cancelled()
    assert pool.shutdown_pending is False
    run = await job_store.get_job_run("job-1", "run-1")
    assert run is not None
    assert run.status is JobStatus.failed
    assert run.completed_at is not None
    job = await job_store.get_job("job-1")
    assert job.status is JobStatus.failed


@pytest.mark.asyncio
async def test_enqueue_repairs_accepted_delivery_even_under_memory_pressure():
    pool = _make_pool(memory_limit_mb=1)
    pool._started = True
    pool._redis = MagicMock(eval=AsyncMock(return_value=1), job_serializer=None)
    with patch.object(pool, "_check_memory", return_value=False):
        await pool.enqueue("job-1", run_id="run-1")
    pool._redis.eval.assert_awaited_once()


@pytest.mark.asyncio
async def test_enqueue_routes_job_to_its_priority_queue():
    pool = _make_pool(payload_ttl_seconds=123)
    fake_redis = MagicMock(
        eval=AsyncMock(return_value=1),
        job_serializer=None,
        expires_extra_ms=86_400_000,
    )
    pool._started = True
    pool._redis = fake_redis

    with patch.object(pool, "_check_memory", return_value=True):
        result = await pool.enqueue("job-1", priority="high", run_id="run-1")

    assert hasattr(result, "result")
    fake_redis.eval.assert_awaited_once()
    assert "test-queue:priority:high" in fake_redis.eval.await_args.args
    assert "123000" in fake_redis.eval.await_args.args
    assert "_defer_until" not in fake_redis.eval.await_args.kwargs


@pytest.mark.asyncio
async def test_enqueue_never_starts_the_pool(monkeypatch):
    pool = _make_pool()
    start = AsyncMock()
    monkeypatch.setattr(pool, "start", start)

    with pytest.raises(RuntimeError, match="before start"):
        await pool.enqueue("job-1", run_id="run-1")

    _attach_worker(pool, monkeypatch, redis=MagicMock())
    await pool.stop()

    with pytest.raises(RuntimeError, match="before start"):
        await pool.enqueue("job-2", run_id="run-2")
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_enqueue_payload_contains_identifiers_only_not_secret_bearing_yaml():
    pool = _make_pool()
    fake_redis = MagicMock(
        eval=AsyncMock(return_value=1),
        job_serializer=None,
        expires_extra_ms=86_400_000,
    )
    pool._started = True
    pool._redis = fake_redis

    await pool.enqueue("job-secret", run_id="run-secret", trigger="scheduled")

    serialized_payload = fake_redis.eval.await_args.args[-2]
    job_def = deserialize_job(serialized_payload)
    assert job_def.function == "scrape_job"
    assert job_def.args == ("job-secret", "run-secret")
    assert job_def.kwargs == {"trigger": "scheduled"}


@pytest.mark.asyncio
async def test_duplicate_enqueue_returns_routing_handle_without_second_delivery():
    pool = _make_pool()
    fake_redis = MagicMock(
        eval=AsyncMock(side_effect=[1, 0]),
        job_serializer=None,
        expires_extra_ms=86_400_000,
    )
    pool._started = True
    pool._redis = fake_redis

    with patch.object(pool, "_check_memory", return_value=True):
        first = await pool.enqueue("job-1", priority="high", run_id="run-1")
        duplicate = await pool.enqueue("job-1", priority="low", run_id="run-1")

    assert hasattr(first, "result")
    assert hasattr(duplicate, "result")
    assert fake_redis.eval.await_count == 2


@pytest.mark.asyncio
async def test_enqueue_requires_run_id():
    pool = _make_pool()
    pool._started = True
    pool._redis = MagicMock(enqueue_job=AsyncMock(return_value=None))

    with patch.object(pool, "_check_memory", return_value=True):
        with pytest.raises(RuntimeError, match="requires a run_id"):
            await pool.enqueue("job-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pipeline_result", "expected"),
    [
        ([0, 0, 1, None, 99.0, None, None], QueueDeliveryState.queued),
        ([0, 0, 1, None, None, 101.0, None], QueueDeliveryState.deferred),
        ([0, 1, 1, 99.0, None, None, None], QueueDeliveryState.in_progress),
        ([1, 0, 0, None, None, None, None], QueueDeliveryState.complete),
        ([0, 0, 0, None, None, None, None], QueueDeliveryState.missing),
    ],
)
async def test_inspect_delivery_checks_fixed_bounded_queue_set(
    pipeline_result,
    expected,
):
    pool = _make_pool(queue_name="inspection-queue")
    redis = MagicMock()
    pool._redis = redis
    pipeline = MagicMock(execute=AsyncMock(return_value=pipeline_result))
    redis.pipeline.return_value.__aenter__.return_value = pipeline

    with patch("scrapeyard.queue.pool.timestamp_ms", return_value=100):
        result = await pool.inspect_delivery("run-inspect")

    assert result is expected
    assert [call.args[0] for call in pipeline.zscore.call_args_list] == [
        "inspection-queue",
        "inspection-queue:priority:high",
        "inspection-queue:priority:normal",
        "inspection-queue:priority:low",
    ]


@pytest.mark.asyncio
async def test_inspect_delivery_treats_orphaned_queue_member_as_missing():
    pool = _make_pool()
    redis = MagicMock()
    pipeline = MagicMock(
        execute=AsyncMock(
            return_value=[0, 0, 0, None, None, 99.0, None]
        )
    )
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pool._redis = redis

    result = await pool.inspect_delivery("run-orphaned")

    assert result is QueueDeliveryState.missing


@pytest.mark.asyncio
async def test_inspect_delivery_fails_closed_on_duplicate_queue_membership():
    pool = _make_pool()
    redis = MagicMock()
    pipeline = MagicMock(
        execute=AsyncMock(
            return_value=[0, 0, 1, None, 99.0, None, 99.0]
        )
    )
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pool._redis = redis

    with pytest.raises(RuntimeError, match="multiple configured queues"):
        await pool.inspect_delivery("run-corrupt")


@pytest.mark.asyncio
async def test_inspect_delivery_requires_connected_redis():
    pool = _make_pool()

    with pytest.raises(RuntimeError, match="active Redis connection"):
        await pool.inspect_delivery("run-missing")


@pytest.mark.asyncio
async def test_priority_handle_caps_poll_sleep_at_hard_timeout():
    pool = _make_pool()
    pool._started = True
    _stub_redis_delivery(pool, (QueueDeliveryState.queued, pool._priority_queues["high"]))
    handle = await pool.enqueue("job-1", run_id="run-timeout")

    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await handle.result(timeout=0.03, poll_delay=0.2)
    elapsed = time.monotonic() - started

    assert elapsed < 0.1


@pytest.mark.asyncio
async def test_priority_handle_does_not_prefer_state_observed_after_deadline():
    pool = _make_pool()
    pool._started = True
    execute = _stub_redis_delivery(
        pool,
        (QueueDeliveryState.queued, pool._priority_queues["high"]),
        QueueDeliveryState.missing,
    )
    handle = await pool.enqueue("job-1", run_id="run-late-missing")

    with pytest.raises(asyncio.TimeoutError):
        await handle.result(timeout=0.03, poll_delay=0.2)

    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_run_reports_unavailable_without_redis():
    result = await _make_pool().cancel_run("run-1")
    assert result.outcome is QueueCancellationOutcome.unavailable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "outcome"),
    [
        (QueueDeliveryState.complete, QueueCancellationOutcome.complete),
        (QueueDeliveryState.missing, QueueCancellationOutcome.missing),
    ],
)
async def test_cancel_run_accepts_already_quiescent_delivery(state, outcome):
    pool = _make_pool()
    _stub_redis_delivery(pool, state)

    result = await pool.cancel_run("run-1")

    assert result.outcome is outcome
    assert result.final_state is state


@pytest.mark.asyncio
async def test_cancel_run_aborts_running_delivery_and_verifies_quiescence():
    pool = _make_pool(cancellation_grace_seconds=3.5)
    _stub_redis_delivery(
        pool,
        (QueueDeliveryState.in_progress, pool._queue_name),
        QueueDeliveryState.complete,
    )
    arq_job = MagicMock(abort=AsyncMock(return_value=True))

    with patch("scrapeyard.queue.pool.Job", return_value=arq_job):
        result = await pool.cancel_run("run-1")

    assert result.outcome is QueueCancellationOutcome.in_progress_cancelled
    assert result.initial_state is QueueDeliveryState.in_progress
    assert result.final_state is QueueDeliveryState.complete
    arq_job.abort.assert_awaited_once_with(timeout=3.5, poll_delay=0.1)


@pytest.mark.asyncio
async def test_a_cancel_run_cancelled_while_arq_aborts_is_cancelled_not_quiescent():
    pool = _make_pool(cancellation_grace_seconds=3.5)
    execute = _stub_redis_delivery(pool, (QueueDeliveryState.in_progress, pool._queue_name))
    waiting = asyncio.Event()
    abort_ended = asyncio.Event()

    async def arq_abort(**_kwargs) -> bool:
        # As arq 0.26 does: its own cancellation reads as an abort that finished.
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return True
        finally:
            abort_ended.set()
        return False

    with patch("scrapeyard.queue.pool.Job", return_value=MagicMock(abort=arq_abort)):
        cancelling = asyncio.create_task(pool.cancel_run("run-1"))
        await waiting.wait()
        cancelling.cancel()

        with pytest.raises(asyncio.CancelledError):
            await cancelling

    await asyncio.wait_for(abort_ended.wait(), timeout=1)
    # Only the first look; no verification ran on a cancelled request.
    execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "outcome", "source_priority"),
    [
        (QueueDeliveryState.queued, QueueCancellationOutcome.queued_cancelled, "high"),
        (QueueDeliveryState.queued, QueueCancellationOutcome.queued_cancelled, None),
        (QueueDeliveryState.deferred, QueueCancellationOutcome.deferred_cancelled, "low"),
    ],
)
async def test_cancel_run_removes_an_unstarted_delivery_without_waiting_for_the_worker(
    initial, outcome, source_priority,
):
    pool = _make_pool()
    queue_name = pool._queue_name if source_priority is None else pool._priority_queues[source_priority]
    _stub_redis_delivery(pool, (initial, queue_name))

    with patch("scrapeyard.queue.pool.Job") as job_cls:
        result = await pool.cancel_run("run-1")

    assert result.outcome is outcome
    assert result.final_state is QueueDeliveryState.missing
    job_cls.assert_not_called()
    _script, key_count, *keys_and_args = pool._redis.eval.await_args.args
    assert keys_and_args[:2] == ["arq:in-progress:run-1", "arq:job:run-1"]
    assert set(keys_and_args[2:key_count]) == set(pool._known_queues)
    assert keys_and_args[key_count:] == ["run-1"]


@pytest.mark.asyncio
async def test_cancel_run_aborts_a_delivery_that_started_before_it_could_be_removed():
    pool = _make_pool(cancellation_grace_seconds=2.0)
    _stub_redis_delivery(
        pool,
        (QueueDeliveryState.queued, pool._priority_queues["normal"]),
        (QueueDeliveryState.in_progress, pool._queue_name),
        QueueDeliveryState.complete,
    )
    pool._redis.eval = AsyncMock(return_value=0)
    arq_job = MagicMock(abort=AsyncMock(return_value=True))

    with patch("scrapeyard.queue.pool.Job", return_value=arq_job):
        result = await pool.cancel_run("run-1")

    assert result.outcome is QueueCancellationOutcome.in_progress_cancelled
    arq_job.abort.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_run_reports_bounded_abort_timeout():
    pool = _make_pool(cancellation_grace_seconds=0.25)
    _stub_redis_delivery(pool, (QueueDeliveryState.in_progress, pool._queue_name))
    arq_job = MagicMock(abort=AsyncMock(side_effect=asyncio.TimeoutError))

    with patch("scrapeyard.queue.pool.Job", return_value=arq_job):
        result = await pool.cancel_run("run-timeout")

    assert result.outcome is QueueCancellationOutcome.timeout


@pytest.mark.asyncio
async def test_cancel_run_reports_redis_failure_without_raising():
    pool = _make_pool()
    pool._redis = MagicMock()
    pool.inspect_delivery = AsyncMock(side_effect=ConnectionError("redis down"))

    result = await pool.cancel_run("run-unavailable")

    assert result.outcome is QueueCancellationOutcome.unavailable


@pytest.mark.asyncio
async def test_execute_without_task_handler_raises_instead_of_succeeding_silently():
    pool = _make_pool()

    with pytest.raises(RuntimeError, match="requires a task_handler"):
        await pool._execute("job-1", run_id="run-1")


@pytest.mark.asyncio
async def test_memory_is_released_only_after_the_last_active_job_finishes():
    pool = _make_pool()
    release = {name: asyncio.Event() for name in ("job-1", "job-2")}

    async def _execute(job_id: str, **_kwargs: Any) -> None:
        await release[job_id].wait()
        if job_id == "job-2":
            raise RuntimeError("scrape crashed")

    pool._execute = AsyncMock(side_effect=_execute)
    with patch("scrapeyard.queue.pool.release_memory") as release_memory:
        tasks = [asyncio.create_task(pool._run_job({}, job_id, job_id)) for job_id in release]
        await asyncio.sleep(0)
        release["job-1"].set()
        await tasks[0]
        release_memory.assert_not_called()

        release["job-2"].set()
        with pytest.raises(RuntimeError):
            await tasks[1]
        release_memory.assert_called_once_with()
