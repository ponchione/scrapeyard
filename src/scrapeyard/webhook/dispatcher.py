"""Webhook dispatcher: bounded durable workers and httpx delivery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx

from scrapeyard.common.async_tools import MonotonicDeadline
from scrapeyard.common.dt import as_utc
from scrapeyard.common.time import utc_now
from scrapeyard.config.schema import WebhookConfig
from scrapeyard.engine.url_guard import resolve_public_url
from scrapeyard.storage.protocols import WebhookOutboxStore
from scrapeyard.webhook.client_pool import WebhookClientPool
from scrapeyard.webhook.http_delivery import send_webhook_request
from scrapeyard.webhook.outcome import (
    RetryPolicy,
    fail_if_exhausted,
    log_delivery_event,
    log_startup_backlog,
    persist_attempt_outcome,
)
from scrapeyard.webhook.types import (
    QueuedWebhookDelivery,
    WebhookDispatchReason,
    WebhookDispatchResult,
    WebhookDispatchStatus,
    WebhookNotifier,
    WebhookRequestConfig,
)

__all__ = [
    "HttpWebhookDispatcher",
    "WebhookDispatchReason",
    "WebhookDispatchResult",
    "WebhookDispatchStatus",
    "WebhookNotifier",
    "WebhookRequestConfig",
]

logger = logging.getLogger(__name__)

_COORDINATOR_ERROR_RETRY_SECONDS = 1.0
_COORDINATOR_MIN_IDLE_DELAY_SECONDS = 0.05


class HttpWebhookDispatcher:
    """Durable dispatcher with one coordinator and a fixed worker pool.

    Persistent delivery limits apply to total attempts, including the first.
    HTTP attempts are made only for durable outbox rows.
    """

    def __init__(
        self,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        *,
        backoff_base: float = 1.0,
        backoff_max: float = 30.0,
        outbox_store: WebhookOutboxStore | None = None,
        max_delivery_attempts: int = 5,
        max_delivery_age_seconds: int = 86400,
        dispatch_concurrency: int = 4,
        dispatch_batch_size: int = 100,
        client_cache_max_size: int = 64,
        client_cache_idle_ttl_seconds: float = 300.0,
    ) -> None:
        if max_delivery_attempts < 1:
            raise ValueError("max_delivery_attempts must be positive")
        if max_delivery_age_seconds < 1:
            raise ValueError("max_delivery_age_seconds must be positive")
        if dispatch_concurrency < 1:
            raise ValueError("dispatch_concurrency must be positive")
        if dispatch_batch_size < dispatch_concurrency:
            raise ValueError("dispatch_batch_size must be >= dispatch_concurrency")

        self._client_pool = WebhookClientPool(
            client_factory=client_factory,
            max_size=client_cache_max_size,
            idle_ttl_seconds=client_cache_idle_ttl_seconds,
        )
        self._startup_lock = asyncio.Lock()
        self._accepting_tasks = True
        self._started = False
        self._stopping = False
        self._outbox_store = outbox_store
        self._retry_policy = RetryPolicy(
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            max_attempts=max_delivery_attempts,
            max_age_seconds=max_delivery_age_seconds,
        )
        self._dispatch_concurrency = dispatch_concurrency
        self._dispatch_batch_size = dispatch_batch_size
        self._queue: asyncio.Queue[QueuedWebhookDelivery] | None = None
        self._wake_event = asyncio.Event()
        self._coordinator_task: asyncio.Task[None] | None = None
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._scheduled_ids: set[str] = set()
        self._active_ids: set[str] = set()

    @property
    def shutdown_pending(self) -> bool:
        """Whether shutdown still owns tasks that may use runtime resources."""

        if not self._stopping:
            return False
        return (
            any(not task.done() for task in self._tasks)
            or self._client_pool.close_pending
        )

    def _background_tasks(self) -> list[asyncio.Task[None]]:
        tasks = list(self._worker_tasks)
        if self._coordinator_task is not None:
            tasks.append(self._coordinator_task)
        return tasks

    @property
    def background_ok(self) -> bool:
        """Whether the coordinator and fixed worker set are all running."""

        return self.background_detail is None

    @property
    def background_detail(self) -> str | None:
        if self._outbox_store is None:
            return None
        if not self._started:
            return "webhook dispatcher not started"
        tasks = self._background_tasks()
        for task in tasks:
            if task.cancelled():
                return "webhook background task stopped"
            if task.done():
                exception = task.exception()
                return (
                    "webhook background task stopped"
                    if exception is None
                    else f"webhook background task failed: {type(exception).__name__}"
                )
        if len(tasks) != self._dispatch_concurrency + 1:
            return "webhook background task set incomplete"
        return None

    async def startup(self) -> None:
        """Start one coordinator and a fixed number of durable workers."""

        async with self._startup_lock:
            if self._started:
                if self.shutdown_pending:
                    raise RuntimeError(
                        "Webhook dispatcher cannot start while tasks from a previous "
                        "shutdown are still running"
                    )
                self._accepting_tasks = True
                return
            if self._outbox_store is None:
                self._accepting_tasks = True
                return
            if any(not task.done() for task in self._tasks):
                raise RuntimeError(
                    "Webhook dispatcher cannot start while tasks from a previous "
                    "shutdown are still running"
                )

            self._accepting_tasks = True
            self._stopping = False
            self._tasks.clear()
            self._worker_tasks.clear()
            self._coordinator_task = None
            self._queue = asyncio.Queue(maxsize=self._dispatch_batch_size)
            self._scheduled_ids.clear()
            self._active_ids.clear()
            self._wake_event.set()
            self._started = True

            await log_startup_backlog(
                self._outbox_store,
                dispatch_concurrency=self._dispatch_concurrency,
                dispatch_batch_size=self._dispatch_batch_size,
            )

            for index in range(self._dispatch_concurrency):
                task = asyncio.create_task(
                    self._worker_loop(index),
                    name=f"scrapeyard-webhook-worker:{index}",
                )
                self._worker_tasks.append(task)
                self._track_task(task)
            self._coordinator_task = asyncio.create_task(
                self._coordinator_loop(),
                name="scrapeyard-webhook-coordinator",
            )
            self._track_task(self._coordinator_task)

    async def send_once(
        self,
        config: WebhookConfig | WebhookRequestConfig,
        payload: dict[str, Any],
    ) -> WebhookDispatchResult:
        """Perform one safety-checked HTTP request without retrying."""

        return await send_webhook_request(
            config,
            payload,
            acquire_client=self._client_pool.acquire,
            release_client=self._client_pool.release,
            resolve_url=resolve_public_url,
            now_fn=utc_now,
        )

    async def notify(self) -> None:
        """Wake bounded workers without recreating an already-durable intent."""

        if not self._accepting_tasks:
            return
        if not self._started:
            await self.startup()
        self._wake_event.set()

    async def shutdown(self, timeout: float | None = None) -> None:
        """Stop scheduling, drain bounded work within grace, then cancel."""

        self._accepting_tasks = False
        self._stopping = True
        self._wake_event.set()
        deadline = MonotonicDeadline(timeout)
        unresolved_phases = await self._stop_background_tasks(deadline)
        if not await self._client_pool.close(deadline):
            unresolved_phases.append("http_client")
        if unresolved_phases:
            raise TimeoutError(
                "Webhook shutdown deadline exceeded in phase(s): " + ", ".join(unresolved_phases)
            )

    async def _stop_background_tasks(
        self,
        deadline: MonotonicDeadline,
    ) -> list[str]:
        unresolved_phases: list[str] = []
        coordinator = self._coordinator_task
        if coordinator is not None and not coordinator.done():
            coordinator.cancel()
            try:
                await deadline.run(asyncio.gather(coordinator, return_exceptions=True))
            except TimeoutError:
                unresolved_phases.append("coordinator")

        queue = self._queue
        queued_at_start = 0 if queue is None else queue.qsize()
        active_at_start = len(self._active_ids)
        timed_out = False
        if queue is not None and (queued_at_start or active_at_start):
            try:
                await deadline.run(queue.join())
            except TimeoutError:
                timed_out = True

        cancelled = 0
        for task in self._worker_tasks:
            if not task.done():
                cancelled += 1
                task.cancel()
        if self._worker_tasks:
            try:
                await deadline.run(asyncio.gather(*self._worker_tasks, return_exceptions=True))
            except TimeoutError:
                await asyncio.sleep(0)
                if any(not task.done() for task in self._worker_tasks):
                    unresolved_phases.append("workers")
                    logger.warning(
                        "Webhook worker cancellation did not acknowledge before "
                        "the shutdown deadline"
                    )

        remaining = (0 if queue is None else queue.qsize()) + len(self._active_ids)
        logger.info(
            "Webhook dispatcher shutdown complete queued_at_start=%s "
            "active_at_start=%s remaining_pending_work=%s "
            "worker_tasks_cancelled=%s grace_timed_out=%s "
            "unresolved_phases=%s recovery_action=%s",
            queued_at_start,
            active_at_start,
            remaining,
            cancelled,
            timed_out,
            ",".join(unresolved_phases) or "none",
            (
                "shutdown_failure"
                if unresolved_phases
                else "resume_pending_on_restart"
                if remaining or timed_out
                else "drained"
            ),
        )

        live_tasks = {task for task in self._tasks if not task.done()}
        self._tasks.intersection_update(live_tasks)
        self._worker_tasks[:] = [task for task in self._worker_tasks if not task.done()]
        if self._coordinator_task is not None and self._coordinator_task.done():
            self._coordinator_task = None
        if live_tasks:
            if "coordinator" not in unresolved_phases and (
                self._coordinator_task is not None and not self._coordinator_task.done()
            ):
                unresolved_phases.append("coordinator")
            if "workers" not in unresolved_phases and self._worker_tasks:
                unresolved_phases.append("workers")
            raise TimeoutError(
                "Webhook shutdown deadline exceeded in phase(s): " + ", ".join(unresolved_phases)
            )

        self._started = False
        self._worker_tasks.clear()
        self._scheduled_ids.clear()
        self._active_ids.clear()
        self._queue = None
        return unresolved_phases

    def _track_task(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _coordinator_loop(self) -> None:
        assert self._outbox_store is not None
        policy = self._retry_policy
        while not self._stopping:
            self._wake_event.clear()
            try:
                now = utc_now()
                exhausted = await self._outbox_store.list_exhausted_pending_headers(
                    attempts_gte=policy.max_attempts,
                    created_at_lte=now - timedelta(seconds=policy.max_age_seconds),
                    limit=self._dispatch_batch_size,
                    exclude_ids=self._scheduled_ids,
                )
                exhausted_count = 0
                for delivery in exhausted:
                    if delivery.delivery_id in self._scheduled_ids:
                        continue
                    exhausted_count += int(
                        await fail_if_exhausted(
                            self._outbox_store, delivery, now=now, policy=policy
                        )
                    )

                due = await self._outbox_store.list_due_pending_headers(
                    now=now,
                    limit=self._dispatch_batch_size,
                    exclude_ids=self._scheduled_ids,
                )
                queued_count = 0
                queue = self._queue
                if queue is None:
                    return
                for delivery in due:
                    if delivery.delivery_id in self._scheduled_ids:
                        continue
                    try:
                        queue.put_nowait(delivery)
                    except asyncio.QueueFull:
                        break
                    self._scheduled_ids.add(delivery.delivery_id)
                    queued_count += 1

                if due or exhausted:
                    logger.info(
                        "Webhook due batch fetched fetched_due_count=%s "
                        "queued_count=%s exhausted_fetched_count=%s "
                        "exhausted_transition_count=%s batch_limit=%s "
                        "recovery_action=bounded_batch_processed",
                        len(due),
                        queued_count,
                        len(exhausted),
                        exhausted_count,
                        self._dispatch_batch_size,
                    )

                if self._stopping:
                    return
                if (
                    queue.full()
                    or (due and queued_count == 0)
                    or (
                        not exhausted_count
                        and self._scheduled_ids
                        and queue.qsize() > self._dispatch_concurrency
                    )
                ):
                    await self._wait_for_wake(_COORDINATOR_ERROR_RETRY_SECONDS)
                    continue
                if (
                    queued_count
                    and len(due) >= self._dispatch_batch_size
                    and queue.qsize() <= self._dispatch_concurrency
                ) or exhausted_count:
                    await asyncio.sleep(0)
                    continue

                await self._wait_until_next_outbox_event()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "Webhook coordinator/store failure error_type=%s "
                    "recovery_action=retry_coordinator",
                    type(exc).__name__,
                )
                await self._wait_for_wake(_COORDINATOR_ERROR_RETRY_SECONDS)

    async def _wait_until_next_outbox_event(self) -> None:
        assert self._outbox_store is not None
        next_due, oldest_pending = await self._outbox_store.next_pending_wakeup(
            exclude_ids=self._scheduled_ids
        )
        age_deadline = (
            None
            if oldest_pending is None
            else as_utc(oldest_pending) + timedelta(seconds=self._retry_policy.max_age_seconds)
        )
        wake_at = min(
            (value for value in (next_due, age_deadline) if value is not None),
            default=None,
        )
        timeout = (
            None
            if wake_at is None
            else max(
                (as_utc(wake_at) - utc_now()).total_seconds(),
                _COORDINATOR_MIN_IDLE_DELAY_SECONDS,
            )
        )
        await self._wait_for_wake(timeout)

    async def _worker_loop(self, worker_index: int) -> None:
        queue = self._queue
        if queue is None:
            return
        while True:
            delivery = await queue.get()
            self._active_ids.add(delivery.delivery_id)
            try:
                await self._process_delivery(delivery)
            except asyncio.CancelledError:
                log_delivery_event(
                    logger.info,
                    "Webhook attempt cancelled",
                    delivery,
                    now=utc_now(),
                    policy=self._retry_policy,
                    reason_code="shutdown_cancelled",
                    recovery_action="leave_pending_for_restart",
                    extra_fmt="worker_index=%s",
                    extra_args=(worker_index,),
                )
                raise
            except Exception as exc:
                log_delivery_event(
                    logger.error,
                    "Webhook worker/store failure",
                    delivery,
                    now=utc_now(),
                    policy=self._retry_policy,
                    reason_code="worker_failure",
                    recovery_action="leave_pending_and_retry",
                    extra_fmt="error_type=%s",
                    extra_args=(type(exc).__name__,),
                )
            finally:
                self._active_ids.discard(delivery.delivery_id)
                self._scheduled_ids.discard(delivery.delivery_id)
                queue.task_done()
                if queue.qsize() <= self._dispatch_concurrency:
                    self._wake_event.set()
            if self._stopping and queue.empty():
                return

    async def _process_delivery(self, delivery: QueuedWebhookDelivery) -> None:
        assert self._outbox_store is not None
        now = utc_now()
        policy = self._retry_policy
        if await fail_if_exhausted(self._outbox_store, delivery, now=now, policy=policy):
            return

        reserved = await self._outbox_store.begin_attempt(
            delivery.delivery_id,
            expected_attempts=delivery.attempts,
            attempted_at=now,
        )
        if reserved is None:
            log_delivery_event(
                logger.info,
                "Webhook attempt reservation no-op",
                delivery,
                now=now,
                policy=policy,
                reason_code="reservation_race",
                recovery_action="skip_duplicate_local_attempt",
            )
            return

        log_delivery_event(
            logger.info,
            "Webhook attempt started",
            reserved,
            now=now,
            policy=policy,
            reason_code="attempt_started",
            recovery_action="http_post",
        )
        request_config = WebhookRequestConfig(
            url=reserved.url,
            headers=reserved.headers,
            timeout=reserved.timeout_seconds,
        )
        try:
            result = await self.send_once(request_config, reserved.payload)
            if not isinstance(result, WebhookDispatchResult):
                raise TypeError("send_once returned an invalid result")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = WebhookDispatchResult(
                WebhookDispatchStatus.permanent_failed,
                f"Non-retryable dispatcher failure: {type(exc).__name__}",
                WebhookDispatchReason.non_retryable_failure,
            )

        await persist_attempt_outcome(
            self._outbox_store,
            reserved,
            result,
            policy=policy,
            now_fn=utc_now,
        )

    async def _wait_for_wake(self, timeout: float | None) -> None:
        try:
            if timeout is None:
                await self._wake_event.wait()
            else:
                await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
        except TimeoutError:
            return
