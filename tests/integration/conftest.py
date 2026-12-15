"""Integration test fixtures with a fully wired FastAPI app."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from httpx import ASGITransport, AsyncClient

from scrapeyard.api.dependencies import (
    close_webhook_dispatcher,
    get_circuit_breaker,
    get_error_store,
    get_job_store,
    get_result_store,
    get_scheduler,
    get_webhook_dispatcher,
    get_worker_pool,
)
from scrapeyard.common.settings import get_settings
from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.main import app
from scrapeyard.queue.cancellation import (
    QueueCancellationOutcome,
    QueueDeliveryState,
    RunCancellationResult,
)
from scrapeyard.queue.worker import scrape_task
from scrapeyard.storage.database import close_db, init_db
from scrapeyard.storage.types import RunOwnershipError


class _FakeQueuedJob:
    def __init__(self, task: asyncio.Task[None]) -> None:
        self._task = task

    async def result(self, timeout: float | None = None, *, poll_delay: float = 0.5) -> None:
        del poll_delay
        await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)


async def poll_until_ready(
    fetch: Callable[[], Awaitable[object]],
    is_ready: Callable[[object], bool],
    *,
    timeout_seconds: float = 5.0,
    initial_delay_seconds: float = 0.02,
    max_delay_seconds: float = 0.2,
    failure_message: str = "Timed out waiting for condition",
) -> object:
    """Poll until is_ready(fetch()) becomes true, using a small back-off."""
    deadline = time.monotonic() + timeout_seconds
    delay = initial_delay_seconds
    last_value: object | None = None

    while time.monotonic() < deadline:
        last_value = await fetch()
        if is_ready(last_value):
            return last_value
        await asyncio.sleep(delay)
        delay = min(delay * 2, max_delay_seconds)

    raise AssertionError(f"{failure_message}. Last value: {last_value!r}")


@pytest.fixture()
async def test_app(monkeypatch):
    """Return a fully initialized app with storage/queue/scheduler running."""
    settings = get_settings()
    await init_db(settings.db_dir)

    pool = get_worker_pool()
    job_store = get_job_store()
    result_store = get_result_store()
    error_store = get_error_store()
    circuit_breaker = get_circuit_breaker()
    webhook_dispatcher = get_webhook_dispatcher()
    background_tasks: set[asyncio.Task[None]] = set()
    tasks_by_run_id: dict[str, asyncio.Task[None]] = {}

    async def _fake_start() -> None:
        return None

    async def _fake_stop() -> None:
        if background_tasks:
            for task in list(background_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*background_tasks, return_exceptions=True)
            background_tasks.clear()
        tasks_by_run_id.clear()

    async def _fake_enqueue(
        job_id: str,
        priority: str = "normal",
        *,
        run_id: str | None = None,
        trigger: str = "adhoc",
    ) -> _FakeQueuedJob:
        del priority

        async def _run() -> None:
            if run_id is not None:
                try:
                    config_yaml = await job_store.get_queued_run_config(job_id, run_id)
                except RunOwnershipError:
                    return
            else:
                config_yaml = (await job_store.get_job(job_id)).config_yaml
            await scrape_task(
                job_id,
                config_yaml,
                run_id=run_id,
                trigger=trigger,
                job_store=job_store,
                result_store=result_store,
                error_store=error_store,
                circuit_breaker=circuit_breaker,
                rate_limiter=LocalDomainRateLimiter(),
                browser_limiter=pool.browser_limiter,
                webhook_dispatcher=webhook_dispatcher,
            )

        task = asyncio.create_task(_run())
        background_tasks.add(task)
        if run_id is not None:
            tasks_by_run_id[run_id] = task
        task.add_done_callback(background_tasks.discard)
        return _FakeQueuedJob(task)

    async def _fake_cancel_run(run_id: str) -> RunCancellationResult:
        task = tasks_by_run_id.get(run_id)
        if task is None:
            return RunCancellationResult(
                run_id,
                QueueCancellationOutcome.missing,
                QueueDeliveryState.missing,
                QueueDeliveryState.missing,
            )
        if task.done():
            return RunCancellationResult(
                run_id,
                QueueCancellationOutcome.complete,
                QueueDeliveryState.complete,
                QueueDeliveryState.complete,
            )
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return RunCancellationResult(
            run_id,
            QueueCancellationOutcome.in_progress_cancelled,
            QueueDeliveryState.in_progress,
            QueueDeliveryState.complete,
        )

    async def _fake_inspect_delivery(run_id: str) -> QueueDeliveryState:
        task = tasks_by_run_id.get(run_id)
        if task is None:
            return QueueDeliveryState.missing
        return (
            QueueDeliveryState.complete
            if task.done()
            else QueueDeliveryState.in_progress
        )

    monkeypatch.setattr(pool, "start", _fake_start)
    monkeypatch.setattr(pool, "stop", _fake_stop)
    monkeypatch.setattr(pool, "enqueue", _fake_enqueue)
    monkeypatch.setattr(pool, "cancel_run", _fake_cancel_run)
    monkeypatch.setattr(pool, "inspect_delivery", _fake_inspect_delivery)

    scheduler = get_scheduler()
    await pool.start()
    await scheduler.start()

    try:
        yield app
    finally:
        scheduler.shutdown()
        await pool.stop()
        await close_webhook_dispatcher(
            timeout=settings.workers_shutdown_grace_seconds,
        )
        await close_db()


@pytest.fixture()
async def client(test_app) -> AsyncIterator[AsyncClient]:
    """HTTP client against the ASGI app."""
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
