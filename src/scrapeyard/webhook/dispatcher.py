"""Webhook dispatcher: bounded durable workers and httpx delivery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from scrapeyard.common.async_tools import MonotonicDeadline, await_with_timeout
from scrapeyard.common.dt import as_utc
from scrapeyard.common.time import utc_now
from scrapeyard.config.schema import WebhookConfig
from scrapeyard.engine.url_guard import resolve_public_url
from scrapeyard.storage.protocols import WebhookOutboxStore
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
# Shutdown stops draining this far into its grace, so that the attempts it then
# cancels can close their connections within the rest.
_DRAIN_FRACTION = 0.75


def _new_client() -> httpx.AsyncClient:
    """Return a client that carries nothing over from one receiver to another.

    It keeps no connection, so hosts that share an address never share a TLS
    session, and it stores no cookies.
    """

    return httpx.AsyncClient(
        trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=0),
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
    )


async def _cancel_and_wait(
    tasks: Iterable[asyncio.Task[None]],
    deadline: MonotonicDeadline,
) -> int:
    """Cancel the live *tasks*, wait for them within *deadline*, return their number."""

    live = [task for task in tasks if not task.done()]
    for task in live:
        task.cancel()
    if live:
        await asyncio.wait(live, timeout=deadline.remaining)
    return len(live)


class HttpWebhookDispatcher:
    """Durable dispatcher with one coordinator and a fixed worker pool.

    Persistent delivery limits apply to total attempts, including the first.
    HTTP attempts are made only for durable outbox rows.
    """

    def __init__(
        self,
        client_factory: Callable[[], httpx.AsyncClient] = _new_client,
        *,
        backoff_base: float = 1.0,
        backoff_max: float = 30.0,
        outbox_store: WebhookOutboxStore | None = None,
        max_delivery_attempts: int = 5,
        max_delivery_age_seconds: int = 86400,
        dispatch_concurrency: int = 4,
        dispatch_batch_size: int = 100,
    ) -> None:
        if max_delivery_attempts < 1:
            raise ValueError("max_delivery_attempts must be positive")
        if max_delivery_age_seconds < 1:
            raise ValueError("max_delivery_age_seconds must be positive")
        if dispatch_concurrency < 1:
            raise ValueError("dispatch_concurrency must be positive")
        if dispatch_batch_size < dispatch_concurrency:
            raise ValueError("dispatch_batch_size must be >= dispatch_concurrency")

        self._client_factory = client_factory
        self._client: httpx.AsyncClient | None = None
        self._startup_lock = asyncio.Lock()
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
        self._queue: asyncio.Queue[QueuedWebhookDelivery] = asyncio.Queue(dispatch_batch_size)
        self._wake_event = asyncio.Event()
        self._coordinator_task: asyncio.Task[None] | None = None
        self._worker_tasks: list[asyncio.Task[None]] = []
        # Deliveries that are queued or that a worker is sending.
        self._scheduled_ids: set[str] = set()

    @property
    def shutdown_pending(self) -> bool:
        """Whether shutdown still owns tasks that may use runtime resources."""

        return self._stopping and any(not task.done() for task in self._background_tasks())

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
            if self.shutdown_pending:
                raise RuntimeError(
                    "Webhook dispatcher cannot start while tasks from a previous "
                    "shutdown are still running"
                )
            self._stopping = False
            if self._started or self._outbox_store is None:
                return
            self._queue = asyncio.Queue(self._dispatch_batch_size)
            self._scheduled_ids.clear()
            self._started = True

            await log_startup_backlog(
                self._outbox_store,
                dispatch_concurrency=self._dispatch_concurrency,
                dispatch_batch_size=self._dispatch_batch_size,
            )

            self._worker_tasks = [
                asyncio.create_task(
                    self._worker_loop(index),
                    name=f"scrapeyard-webhook-worker:{index}",
                )
                for index in range(self._dispatch_concurrency)
            ]
            self._coordinator_task = asyncio.create_task(
                self._coordinator_loop(),
                name="scrapeyard-webhook-coordinator",
            )

    async def send_once(
        self,
        config: WebhookConfig | WebhookRequestConfig,
        payload: dict[str, Any],
    ) -> WebhookDispatchResult:
        """Perform one safety-checked HTTP request without retrying."""

        if self._client is None:
            self._client = self._client_factory()
        return await send_webhook_request(
            config,
            payload,
            client=self._client,
            resolve_url=resolve_public_url,
            now_fn=utc_now,
        )

    async def notify(self) -> None:
        """Wake bounded workers without recreating an already-durable intent."""

        if self._stopping:
            return
        if not self._started:
            await self.startup()
        self._wake_event.set()

    async def shutdown(self, timeout: float | None = None) -> None:
        """Stop scheduling, drain bounded work within grace, then cancel."""

        self._stopping = True
        deadline = MonotonicDeadline(timeout)
        unresolved_phases = await self._stop_background_tasks(deadline)
        # A worker that is still running may still use the client.
        if not unresolved_phases and self._client is not None:
            client, self._client = self._client, None
            try:
                await deadline.run(client.aclose())
            except TimeoutError:
                unresolved_phases.append("http_client")
        if unresolved_phases:
            raise TimeoutError(
                "Webhook shutdown deadline exceeded in phase(s): " + ", ".join(unresolved_phases)
            )

    async def _stop_background_tasks(
        self,
        deadline: MonotonicDeadline,
    ) -> list[str]:
        """Drain, then cancel; return the phases whose tasks are still running."""

        coordinator = self._coordinator_task
        if coordinator is not None:
            await _cancel_and_wait([coordinator], deadline)

        queued_at_start = self._queue.qsize()
        active_at_start = len(self._scheduled_ids) - queued_at_start
        timed_out = False
        if self._scheduled_ids:
            grace = deadline.remaining
            try:
                await await_with_timeout(
                    self._queue.join(),
                    timeout=None if grace is None else grace * _DRAIN_FRACTION,
                )
            except TimeoutError:
                timed_out = True

        cancelled = await _cancel_and_wait(self._worker_tasks, deadline)
        self._worker_tasks = [task for task in self._worker_tasks if not task.done()]
        self._started = False

        unresolved_phases: list[str] = []
        if coordinator is not None and not coordinator.done():
            unresolved_phases.append("coordinator")
        else:
            self._coordinator_task = None
        if self._worker_tasks:
            unresolved_phases.append("workers")

        remaining = len(self._scheduled_ids)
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

        return unresolved_phases

    async def _coordinator_loop(self) -> None:
        assert self._outbox_store is not None
        while not self._stopping:
            self._wake_event.clear()
            try:
                due = await self._outbox_store.list_due_pending_headers(
                    now=utc_now(),
                    limit=self._dispatch_batch_size,
                    exclude_ids=self._scheduled_ids,
                )
                queued_count = 0
                for delivery in due:
                    if self._queue.full():
                        break
                    self._queue.put_nowait(delivery)
                    self._scheduled_ids.add(delivery.delivery_id)
                    queued_count += 1

                if due:
                    logger.info(
                        "Webhook due batch fetched fetched_due_count=%s "
                        "queued_count=%s batch_limit=%s "
                        "recovery_action=bounded_batch_processed",
                        len(due),
                        queued_count,
                        self._dispatch_batch_size,
                    )

                if self._queue.full() or self._queue.qsize() > self._dispatch_concurrency:
                    # A worker wakes this loop once the queue runs low.
                    await self._wait_for_wake(_COORDINATOR_ERROR_RETRY_SECONDS)
                else:
                    await self._wait_until_next_outbox_event()
            except Exception as exc:
                logger.error(
                    "Webhook coordinator/store failure error_type=%s "
                    "recovery_action=retry_coordinator",
                    type(exc).__name__,
                )
                await self._wait_for_wake(_COORDINATOR_ERROR_RETRY_SECONDS)

    async def _wait_until_next_outbox_event(self) -> None:
        assert self._outbox_store is not None
        next_due = await self._outbox_store.next_pending_wakeup(exclude_ids=self._scheduled_ids)
        await self._wait_for_wake(
            None
            if next_due is None
            else max(
                (as_utc(next_due) - utc_now()).total_seconds(),
                _COORDINATOR_MIN_IDLE_DELAY_SECONDS,
            )
        )

    async def _worker_loop(self, worker_index: int) -> None:
        queue = self._queue
        while True:
            delivery = await queue.get()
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
                # While the store fails, the row stays due: without a pause it
                # is retried, or a delivered webhook resent, in a tight loop.
                await asyncio.sleep(_COORDINATOR_ERROR_RETRY_SECONDS)
            finally:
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
