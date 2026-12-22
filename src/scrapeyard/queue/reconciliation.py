"""Startup reconciliation for SQLite queued state and arq delivery state."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from scrapeyard.common.time import utc_now
from scrapeyard.config.loader import load_config
from scrapeyard.queue.pool import QueueDeliveryState, WorkerPool
from scrapeyard.runtime.background import BackgroundLoopMonitor
from scrapeyard.storage.protocols import JobStore
from scrapeyard.storage.types import StaleQueuedJob

logger = logging.getLogger(__name__)

_ACTIVE_DELIVERY_STATES = {
    QueueDeliveryState.queued,
    QueueDeliveryState.deferred,
    QueueDeliveryState.in_progress,
}


# Each names the count it adds to in the summary.
_QueuedJobOutcome = Literal["queue_present", "recovered", "failed", "race_noop"]


class QueuedReconciliationError(RuntimeError):
    """Raised when startup cannot safely inspect authoritative Redis state."""


@dataclass(frozen=True, slots=True)
class QueuedReconciliationSummary:
    """Operational counts from one complete startup reconciliation pass."""

    inspected: int = 0
    queue_present: int = 0
    recovered: int = 0
    failed: int = 0
    race_noop: int = 0


def start_periodic_loop(
    *,
    service_name: str,
    task_name: str,
    interval_seconds: float,
    step: Callable[[], Awaitable[None]],
    failure_message: str,
    log: logging.Logger = logger,
    monitor: BackgroundLoopMonitor | None = None,
) -> asyncio.Task[None]:
    """Run an interval-bounded async repair step under loop supervision."""

    loop_monitor = monitor or BackgroundLoopMonitor(
        service_name,
        interval_seconds=interval_seconds,
    )

    async def _loop() -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await step()
                loop_monitor.record_success()
            except Exception as exc:
                loop_monitor.record_failure(exc)
                log.exception(failure_message)

    task = asyncio.create_task(_loop(), name=task_name)
    loop_monitor.bind(task)
    return task


async def reconcile_stale_queued_job(
    job: StaleQueuedJob,
    *,
    job_store: JobStore,
    worker_pool: WorkerPool,
    queued_claim_timeout_seconds: int,
    stale_before: datetime,
    inspected_at: datetime,
) -> _QueuedJobOutcome:
    """Reconcile one stale SQLite queue owner against authoritative arq state."""

    comparable_now = inspected_at.replace(tzinfo=None) if job.queued_at.tzinfo is None else inspected_at
    age = max(0.0, (comparable_now - job.queued_at).total_seconds())
    policy = (
        "scheduled_reenqueue_accepted_delivery_original_run"
        if job.trigger == "scheduled"
        else "adhoc_reenqueue_original_run"
    )

    def _log(level: int, message: str, action: str, detail: str = "") -> None:
        logger.log(
            level,
            "%s job_id=%s run_id=%s queued_age_seconds=%.3f timeout_seconds=%s "
            "trigger=%s recovery_policy=%s recovery_action=%s%s",
            message,
            job.job_id,
            job.run_id,
            age,
            queued_claim_timeout_seconds,
            job.trigger,
            policy,
            action,
            detail and f" {detail}",
        )

    async def _fail(action: str, *, expected_queued_at: datetime) -> _QueuedJobOutcome:
        if await job_store.fail_queued_run_recovery(
            job.job_id,
            job.run_id,
            expected_queued_at=expected_queued_at,
            failed_at=inspected_at,
        ):
            _log(logging.ERROR, "Queued reconciliation conditionally failed delivery", action)
            return "failed"
        _log(
            logging.INFO, "Queued reconciliation CAS no-op",
            f"{action}_race_noop", "ownership_outcome=lost",
        )
        return "race_noop"

    try:
        delivery_state = await worker_pool.inspect_delivery(job.run_id)
    except Exception as exc:
        _log(
            logging.ERROR, "Redis queued-delivery inspection failed",
            "fail_closed", f"error_type={type(exc).__name__}",
        )
        raise QueuedReconciliationError(
            f"Redis delivery inspection failed for job_id={job.job_id!r} run_id={job.run_id!r}"
        ) from exc

    redis_state = f"redis_state={delivery_state.value}"
    if delivery_state in _ACTIVE_DELIVERY_STATES:
        _log(
            logging.INFO, "Queued reconciliation found active delivery",
            "queue_present_noop", redis_state,
        )
        return "queue_present"

    if delivery_state is QueueDeliveryState.complete:
        return await _fail(
            "failed_completed_arq_record_without_sqlite_claim", expected_queued_at=job.queued_at
        )

    _log(
        logging.WARNING, "Queued reconciliation found missing delivery",
        "prepare_reenqueue", redis_state,
    )
    try:
        config = await asyncio.to_thread(load_config, job.config_yaml)
    except Exception as exc:
        _log(
            logging.ERROR, "Queued recovery config reconstruction failed",
            "fail_invalid_stored_config", f"error_type={type(exc).__name__}",
        )
        return await _fail(
            "failed_unreconstructable_stored_config", expected_queued_at=job.queued_at
        )

    reserved = await job_store.reserve_queued_run_recovery(
        job.job_id,
        job.run_id,
        expected_queued_at=job.queued_at,
        stale_before=stale_before,
        reserved_at=inspected_at,
    )
    if not reserved:
        _log(
            logging.INFO, "Queued reconciliation CAS no-op",
            "reenqueue_original_run", "ownership_outcome=lost",
        )
        return "race_noop"

    try:
        await worker_pool.enqueue(
            job.job_id,
            priority=config.execution.priority.value,
            run_id=job.run_id,
            trigger=job.trigger,
        )
    except Exception as exc:
        _log(
            logging.ERROR, "Queued recovery enqueue failed",
            "conditionally_fail_delivery", f"error_type={type(exc).__name__}",
        )
        return await _fail("failed_recovery_enqueue", expected_queued_at=inspected_at)

    _log(
        logging.WARNING, "Queued reconciliation restored missing delivery",
        "reenqueued_original_run",
    )
    return "recovered"


async def reconcile_stale_queued_jobs(
    *,
    job_store: JobStore,
    worker_pool: WorkerPool,
    queued_claim_timeout_seconds: int,
    now: datetime | None = None,
    batch_size: int | None = None,
    batch_offset: int = 0,
) -> QueuedReconciliationSummary:
    """Reconcile stale SQLite queue ownership against direct arq state.

    Both ad-hoc and scheduled deliveries retain the accepted ``run_id``. A
    scheduled job that has since been disabled still recovers this already
    accepted occurrence; ``schedule_enabled`` controls only future cron fires.
    """
    inspected_at = now or utc_now()
    stale_before = inspected_at - timedelta(seconds=queued_claim_timeout_seconds)
    stale_jobs = await job_store.list_stale_queued_jobs(
        stale_before,
        limit=batch_size,
        offset=batch_offset,
    )
    logger.info(
        "Queued reconciliation inspected stale_count=%s timeout_seconds=%s "
        "recovery_action=inspection_complete",
        len(stale_jobs),
        queued_claim_timeout_seconds,
    )

    outcomes: Counter[str] = Counter()
    for job in stale_jobs:
        outcome = await reconcile_stale_queued_job(
            job,
            job_store=job_store,
            worker_pool=worker_pool,
            queued_claim_timeout_seconds=queued_claim_timeout_seconds,
            stale_before=stale_before,
            inspected_at=inspected_at,
        )
        outcomes[outcome] += 1

    summary = QueuedReconciliationSummary(inspected=len(stale_jobs), **outcomes)
    logger.info(
        "Queued reconciliation finished inspected_count=%s queue_present_count=%s "
        "recovered_count=%s failed_count=%s race_noop_count=%s "
        "timeout_seconds=%s recovery_action=reconciliation_complete",
        summary.inspected,
        summary.queue_present,
        summary.recovered,
        summary.failed,
        summary.race_noop,
        queued_claim_timeout_seconds,
    )
    return summary


def start_queued_reconciliation_loop(
    *,
    job_store: JobStore,
    worker_pool: WorkerPool,
    queued_claim_timeout_seconds: int,
    interval_seconds: float,
    batch_size: int,
    monitor: BackgroundLoopMonitor | None = None,
) -> asyncio.Task[None]:
    """Periodically repair a bounded batch of stale accepted deliveries."""

    batch_offset = 0

    async def _step() -> None:
        nonlocal batch_offset
        summary = await reconcile_stale_queued_jobs(
            job_store=job_store,
            worker_pool=worker_pool,
            queued_claim_timeout_seconds=queued_claim_timeout_seconds,
            batch_size=batch_size,
            batch_offset=batch_offset,
        )
        # Recovered and failed rows leave the stale set, so the next
        # page starts after only the rows that are still stale.
        batch_offset = (
            batch_offset + summary.queue_present
            if summary.inspected == batch_size
            else 0
        )

    return start_periodic_loop(
        service_name="queued_reconciliation",
        task_name="scrapeyard-queued-reconciliation",
        interval_seconds=interval_seconds,
        step=_step,
        failure_message="Periodic queued reconciliation failed; retrying next interval",
        log=logger,
        monitor=monitor,
    )
