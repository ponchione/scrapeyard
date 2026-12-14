"""FastAPI dependency functions for storage, queue, and resilience instances."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache

from arq.connections import ArqRedis, RedisSettings

from scrapeyard.api.result_responses import ResultResponseThreadPool
from scrapeyard.common.run_threads import RunThreadPool
from scrapeyard.common.settings import get_settings
from scrapeyard.common.time import utc_now
from scrapeyard.engine.domain_guard import DomainGuard, LocalDomainGuard, RedisDomainGuard
from scrapeyard.engine.rate_limiter import (
    DomainRateLimiter,
    LocalDomainRateLimiter,
    RedisDomainRateLimiter,
)
from scrapeyard.engine.resilience import CircuitBreaker
from scrapeyard.queue.browser_limiter import BrowserExecutionLimiter
from scrapeyard.queue.pool import WorkerPool
from scrapeyard.queue.terminal_reconciliation import reconcile_terminal_webhook_intents
from scrapeyard.queue.worker import scrape_task
from scrapeyard.scheduler.cron import SchedulerService
from scrapeyard.storage.error_store import SQLiteErrorStore
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.protocols import ErrorStore, JobStore, ResultStore, WebhookOutboxStore
from scrapeyard.storage.result_store import LocalResultStore
from scrapeyard.storage.types import RunOwnershipError
from scrapeyard.storage.webhook_outbox import SQLiteWebhookOutboxStore
from scrapeyard.webhook.dispatcher import HttpWebhookDispatcher

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeServices:
    result_store: ResultStore
    webhook_outbox_store: WebhookOutboxStore
    webhook_dispatcher: HttpWebhookDispatcher
    worker_pool: WorkerPool
    scheduler: SchedulerService


@lru_cache(maxsize=1)
def get_run_thread_pool() -> RunThreadPool:
    """Return the process-wide bounded executor for run-owned blocking work."""

    return RunThreadPool(get_settings().run_thread_max_workers)


@lru_cache(maxsize=1)
def get_result_response_thread_pool() -> ResultResponseThreadPool:
    """Return dedicated bounded capacity for large API result rendering."""

    return ResultResponseThreadPool(get_settings().api_result_thread_max_workers)


@lru_cache(maxsize=1)
def get_job_store() -> JobStore:
    return SQLiteJobStore()


@lru_cache(maxsize=1)
def get_error_store() -> ErrorStore:
    return SQLiteErrorStore()


@lru_cache(maxsize=1)
def get_result_store() -> ResultStore:
    settings = get_settings()
    job_store = get_job_store()

    async def _lookup(job_id: str) -> tuple[str, str]:
        job = await job_store.get_job_metadata(job_id)
        return job.project, job.name

    async def _active_lookup(project: str, job_name: str, run_id: str) -> bool:
        return await job_store.result_run_is_active(project, job_name, run_id)

    active_runs_snapshot: Callable[[], Awaitable[set[tuple[str, str, str]]]] | None = None
    if isinstance(job_store, SQLiteJobStore):
        active_runs_snapshot = job_store.list_active_run_identities
    elif "list_active_run_identities" in getattr(job_store, "__dict__", ()):
        candidate = job_store.__dict__["list_active_run_identities"]
        if callable(candidate):
            active_runs_snapshot = candidate

    return LocalResultStore(
        settings.storage_results_dir,
        _lookup,
        _active_lookup,
        active_runs_snapshot=active_runs_snapshot,
        max_serialized_result_bytes=settings.run_max_serialized_result_bytes,
        max_artifact_tree_bytes=(
            2
            * (
                settings.run_max_serialized_result_bytes
                + settings.run_max_browser_debug_bytes
            )
        ),
        max_artifact_tree_entries=(
            settings.storage_reconciliation_max_entries_per_run
        ),
    )


@lru_cache(maxsize=1)
def get_circuit_breaker() -> CircuitBreaker:
    settings = get_settings()
    return CircuitBreaker(
        max_consecutive_failures=settings.circuit_breaker_max_failures,
        cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
        max_domains=settings.circuit_breaker_max_domains,
        inactive_ttl_seconds=settings.circuit_breaker_inactive_ttl_seconds,
    )


@lru_cache(maxsize=1)
def get_webhook_outbox_store() -> WebhookOutboxStore:
    return SQLiteWebhookOutboxStore()


@lru_cache(maxsize=1)
def get_webhook_dispatcher() -> HttpWebhookDispatcher:
    settings = get_settings()
    return HttpWebhookDispatcher(
        outbox_store=get_webhook_outbox_store(),
        max_delivery_attempts=settings.webhook_max_delivery_attempts,
        max_delivery_age_seconds=settings.webhook_max_delivery_age_seconds,
        dispatch_concurrency=settings.webhook_dispatch_concurrency,
        dispatch_batch_size=settings.webhook_dispatch_batch_size,
        client_cache_max_size=settings.webhook_client_cache_max_size,
        client_cache_idle_ttl_seconds=settings.webhook_client_cache_idle_ttl_seconds,
    )


async def close_webhook_dispatcher(*, timeout: float | None = None) -> None:
    """Close the cached webhook dispatcher if it has been instantiated."""
    if get_webhook_dispatcher.cache_info().currsize == 0:
        return
    await get_webhook_dispatcher().shutdown(timeout=timeout)


class _RateLimiterHolder:
    """Holds the rate limiter singleton.

    Not @lru_cache because RedisDomainRateLimiter needs an async Redis
    connection that isn't available at import time.
    """

    def __init__(self) -> None:
        self._instance: DomainRateLimiter | None = None

    def init(self, redis: ArqRedis | None = None) -> DomainRateLimiter:
        """Create and store the rate limiter.

        Called from lifespan after Redis is available. When
        domain_rate_limit_shared is True and a redis handle is provided,
        uses RedisDomainRateLimiter; otherwise LocalDomainRateLimiter.
        """
        settings = get_settings()
        if settings.domain_rate_limit_shared and redis is not None:
            self._instance = RedisDomainRateLimiter(redis)
        else:
            self._instance = LocalDomainRateLimiter(
                max_domains=settings.domain_rate_limit_max_domains,
            )
        return self._instance

    def get(self) -> DomainRateLimiter:
        """Return the rate limiter. Auto-initialises on first call if needed."""
        if self._instance is None:
            return self.init()
        return self._instance

    def reset(self) -> None:
        """Clear the singleton (for test teardown)."""
        self._instance = None


_rate_limiter_holder = _RateLimiterHolder()


def init_rate_limiter(redis: ArqRedis | None = None) -> DomainRateLimiter:
    """Create and store the rate limiter singleton."""
    return _rate_limiter_holder.init(redis)


def get_rate_limiter() -> DomainRateLimiter:
    """Return the rate limiter singleton. Must call init_rate_limiter() first."""
    return _rate_limiter_holder.get()


def reset_rate_limiter() -> None:
    """Reset the rate limiter singleton (for test teardown)."""
    _rate_limiter_holder.reset()


class _DomainGuardHolder:
    """Holds the domain guard singleton (Redis-backed once Redis is available)."""

    def __init__(self) -> None:
        self._instance: DomainGuard | None = None

    def init(self, redis: ArqRedis | None = None) -> DomainGuard:
        settings = get_settings()
        if settings.domain_rate_limit_shared and redis is not None:
            self._instance = RedisDomainGuard(redis)
        else:
            self._instance = LocalDomainGuard(
                max_domains=settings.domain_rate_limit_max_domains,
            )
        return self._instance

    def get(self) -> DomainGuard:
        if self._instance is None:
            return self.init()
        return self._instance

    def reset(self) -> None:
        self._instance = None


_domain_guard_holder = _DomainGuardHolder()


def init_domain_guard(redis: ArqRedis | None = None) -> DomainGuard:
    """Create and store the domain guard singleton."""
    return _domain_guard_holder.init(redis)


def get_domain_guard() -> DomainGuard:
    """Return the per-domain page budget and denial cooldown guard."""
    return _domain_guard_holder.get()


def reset_cached_dependencies() -> None:
    """Clear cached dependency singletons and reset non-cached runtime holders."""
    if get_run_thread_pool.cache_info().currsize:
        get_run_thread_pool().shutdown()
    if get_result_response_thread_pool.cache_info().currsize:
        get_result_response_thread_pool().shutdown()
    for cached_fn in (
        get_run_thread_pool,
        get_result_response_thread_pool,
        get_job_store,
        get_error_store,
        get_result_store,
        get_circuit_breaker,
        get_webhook_outbox_store,
        get_webhook_dispatcher,
        get_worker_pool,
        get_scheduler,
    ):
        cached_fn.cache_clear()
    reset_rate_limiter()
    _domain_guard_holder.reset()


@lru_cache(maxsize=1)
def get_worker_pool() -> WorkerPool:
    settings = get_settings()
    job_store = get_job_store()
    result_store = get_result_store()
    error_store = get_error_store()
    circuit_breaker = get_circuit_breaker()

    webhook_dispatcher = get_webhook_dispatcher()

    async def _task_handler(
        job_id: str,
        *,
        run_id: str,
        trigger: str = "adhoc",
        browser_limiter: BrowserExecutionLimiter,
    ) -> None:
        try:
            config_yaml = await job_store.get_queued_run_config(job_id, run_id)
        except RunOwnershipError:
            logger.info(
                "Skipping superseded or terminal queue delivery "
                "job_id=%s run_id=%s",
                job_id,
                run_id,
            )
            return
        except Exception as exc:
            logger.error(
                "Accepted queue configuration could not be loaded "
                "job_id=%s run_id=%s error_type=%s",
                job_id,
                run_id,
                type(exc).__name__,
            )
            try:
                await job_store.fail_owned_run(
                    job_id,
                    run_id,
                    utc_now(),
                    error_count=1,
                )
            except RunOwnershipError:
                return
            try:
                await reconcile_terminal_webhook_intents(
                    job_store=job_store,
                    result_store=result_store,
                )
            except Exception:
                logger.exception(
                    "Pre-claim failure webhook reconciliation failed "
                    "job_id=%s run_id=%s",
                    job_id,
                    run_id,
                )
            await webhook_dispatcher.notify()
            return
        await scrape_task(
            job_id,
            config_yaml,
            run_id=run_id,
            trigger=trigger,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            circuit_breaker=circuit_breaker,
            rate_limiter=get_rate_limiter(),
            browser_limiter=browser_limiter,
            webhook_dispatcher=webhook_dispatcher,
            domain_guard=get_domain_guard(),
        )

    return WorkerPool(
        max_concurrent=settings.workers_max_concurrent,
        max_browsers=settings.workers_max_browsers,
        memory_limit_mb=settings.workers_memory_limit_mb,
        browser_memory_reserve_mb=settings.workers_browser_memory_reserve_mb,
        redis_settings=RedisSettings.from_dsn(settings.redis_dsn),
        queue_name=settings.queue_name,
        task_handler=_task_handler,
        cancellation_grace_seconds=settings.workers_cancellation_grace_seconds,
        payload_ttl_seconds=settings.workers_queue_payload_ttl_seconds,
        job_timeout_seconds=(
            settings.run_max_duration_seconds
            + settings.workers_cancellation_grace_seconds
        ),
    )


@lru_cache(maxsize=1)
def get_scheduler() -> SchedulerService:
    settings = get_settings()
    return SchedulerService(
        worker_pool=get_worker_pool(),
        job_store=get_job_store(),
        jitter_max_seconds=settings.scheduler_jitter_max_seconds,
        queued_claim_timeout_seconds=settings.workers_queued_claim_timeout_seconds,
        running_heartbeat_timeout_seconds=(
            settings.workers_running_heartbeat_timeout_seconds
        ),
        result_store=get_result_store(),
        misfire_grace_seconds=settings.scheduler_misfire_grace_seconds,
        webhook_notifier=get_webhook_dispatcher(),
    )


def build_runtime_services() -> RuntimeServices:
    """Materialize the cached runtime singletons used during app lifespan."""
    return RuntimeServices(
        result_store=get_result_store(),
        webhook_outbox_store=get_webhook_outbox_store(),
        webhook_dispatcher=get_webhook_dispatcher(),
        worker_pool=get_worker_pool(),
        scheduler=get_scheduler(),
    )
