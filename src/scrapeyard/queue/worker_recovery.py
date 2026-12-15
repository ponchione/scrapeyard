"""Budget exhaustion, cancellation, ownership-loss, and crash recovery for scrape tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from scrapeyard.common.async_tools import await_cleanup
from scrapeyard.common.budgets import BudgetExceeded
from scrapeyard.common.time import utc_now
from scrapeyard.config.schema import GroupBy
from scrapeyard.engine.url_guard import redact_userinfo_in_text
from scrapeyard.models.job import ActionTaken, BudgetErrorDetails, ErrorType, JobStatus
from scrapeyard.queue.error_records import build_error_record
from scrapeyard.queue.heartbeat import RunHeartbeat, RunHeartbeatLeaseLost
from scrapeyard.queue.run_lifecycle import dispatch_webhook, handle_crash, save_run_result
from scrapeyard.queue.worker_context import JobExecutionContext
from scrapeyard.queue.worker_output import annotate_run_output
from scrapeyard.storage.protocols import ErrorStore, JobStore, ResultStore
from scrapeyard.storage.types import RunOwnershipError, SaveResultMeta
from scrapeyard.storage.webhook_outbox import WebhookDeliveryCreate
from scrapeyard.webhook.dispatcher import WebhookNotifier
from scrapeyard.webhook.payload import build_terminal_webhook_delivery

logger = logging.getLogger(__name__)

# Only the owning worker's finalize_owned_run writes these run statuses.
_OWNER_FINALIZED_STATUSES = frozenset({JobStatus.complete, JobStatus.partial})


@dataclass(slots=True)
class RunRecovery:
    """Shared worker dependencies and run identity for recovery paths."""

    job_id: str
    run_id: str | None
    context: JobExecutionContext | None
    heartbeat: RunHeartbeat | None
    job_store: JobStore
    result_store: ResultStore
    error_store: ErrorStore
    webhook_dispatcher: WebhookNotifier | None
    now_fn: Callable[[], datetime] = utc_now


def exception_detail(exc: Exception) -> str:
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return redact_userinfo_in_text(detail)


def heartbeat_cutoff(context: JobExecutionContext, now: datetime) -> datetime:
    return now - timedelta(
        seconds=context.settings.workers_running_heartbeat_timeout_seconds
    )


async def error_count_snapshot(recovery: RunRecovery) -> int:
    if recovery.run_id is None:
        return 0
    try:
        return await recovery.error_store.count_errors_for_run(recovery.run_id)
    except Exception as exc:
        logger.warning(
            "Terminal error-count snapshot unavailable "
            "job_id=%s run_id=%s terminal_status=%s "
            "recovery_action=use_zero_error_count error_type=%s",
            recovery.job_id,
            recovery.run_id,
            JobStatus.failed.value,
            type(exc).__name__,
        )
        return 0


async def finalize_owned_terminal_run(
    *,
    context: JobExecutionContext,
    job_store: JobStore,
    status: JobStatus,
    record_count: int,
    error_count: int,
    completed_at: datetime,
    result_path: str | None,
    result_count: int | None,
    before_finalize: Callable[[], None] | None = None,
) -> WebhookDeliveryCreate | None:
    """Persist terminal run status and durable webhook intent under ownership CAS."""
    webhook_delivery = build_terminal_webhook_delivery(
        config=context.config,
        config_hash=context.config_hash,
        job_id=context.job_id,
        status=status,
        run_id=context.run_id,
        result_path=result_path,
        result_count=result_count,
        error_count=error_count,
        started_at=context.started_at,
        completed_at=completed_at,
    )
    if before_finalize is not None:
        before_finalize()
    context.finalized_completed_at = completed_at
    await job_store.finalize_owned_run(
        context.job_id,
        context.run_id,
        status.value,
        record_count,
        error_count,
        completed_at,
        heartbeat_cutoff(context, completed_at),
        webhook_delivery=webhook_delivery,
    )
    context.committed_status = status.value
    return webhook_delivery


async def run_finalized_by_owner(recovery: RunRecovery, run_id: str) -> bool:
    """Whether this run's own finalization committed despite the caller's error."""
    try:
        run = await recovery.job_store.get_job_run(recovery.job_id, run_id)
    except Exception as exc:
        logger.warning(
            "Run status unavailable before discarding result artifact "
            "job_id=%s run_id=%s error_type=%s",
            recovery.job_id,
            run_id,
            type(exc).__name__,
        )
        return False
    if run is None:
        return False
    owner_completed_at = (
        None if recovery.context is None else recovery.context.finalized_completed_at
    )
    return run.status in _OWNER_FINALIZED_STATUSES or (
        owner_completed_at is not None and run.completed_at == owner_completed_at
    )


async def discard_unowned_result(recovery: RunRecovery) -> None:
    run_id = recovery.run_id
    if run_id is None:
        return
    if await run_finalized_by_owner(recovery, run_id):
        logger.warning(
            "Kept result artifact of a run finalized before the worker stopped "
            "job_id=%s run_id=%s",
            recovery.job_id,
            run_id,
        )
        return
    try:
        deleted = await recovery.result_store.delete_result(recovery.job_id, run_id)
    except Exception as exc:
        logger.error(
            "Failed to discard unowned result artifact job_id=%s run_id=%s "
            "error_type=%s",
            recovery.job_id,
            run_id,
            type(exc).__name__,
        )
    else:
        if deleted:
            logger.warning(
                "Discarded result artifact after ownership loss job_id=%s run_id=%s",
                recovery.job_id,
                run_id,
            )


async def handle_execution_crash(recovery: RunRecovery) -> bool:
    failed_at = recovery.now_fn()
    error_count = await error_count_snapshot(recovery)
    context = recovery.context
    delivery = (
        None
        if context is None or recovery.run_id is None
        else build_terminal_webhook_delivery(
            config=context.config,
            config_hash=context.config_hash,
            job_id=recovery.job_id,
            status=JobStatus.failed,
            run_id=recovery.run_id,
            result_path=None,
            result_count=0,
            error_count=error_count,
            started_at=context.started_at,
            completed_at=failed_at,
        )
    )
    committed = await handle_crash(
        recovery.job_id,
        recovery.run_id,
        recovery.job_store,
        failed_at=failed_at,
        heartbeat_cutoff=None if context is None else heartbeat_cutoff(context, failed_at),
        error_count=error_count,
        webhook_delivery=delivery,
    )
    if committed:
        if context is not None:
            context.committed_status = JobStatus.failed.value
        await dispatch_webhook(
            webhook_dispatcher=recovery.webhook_dispatcher,
            delivery=delivery,
        )
    return committed


async def handle_budget_stop(
    recovery: RunRecovery,
    error: BudgetExceeded,
) -> bool:
    """Fail a run that hit a hard run limit, falling back to crash handling."""
    context = recovery.context
    if context is None:
        logger.error(
            "Budget limit exceeded without execution context "
            "job_id=%s run_id=%s limit_name=%s configured_limit=%s observed_amount=%s",
            recovery.job_id,
            recovery.run_id,
            error.limit_name.value,
            error.configured_limit,
            error.observed_amount,
        )
        return await handle_execution_crash(recovery)
    try:
        return await handle_budget_exhaustion(recovery, context, error)
    except Exception as handler_exc:
        if recovery.heartbeat is not None:
            await recovery.heartbeat.stop()
        logger.error(
            "Budget failure handling crashed job_id=%s run_id=%s error_type=%s",
            recovery.job_id,
            context.run_id,
            type(handler_exc).__name__,
        )
        await discard_unowned_result(recovery)
        return await handle_execution_crash(recovery)


async def handle_worker_cancellation(recovery: RunRecovery) -> bool:
    """Record the outcome of a cancelled run; return whether to propagate cancellation."""
    heartbeat = recovery.heartbeat
    lease_lost = heartbeat is not None and heartbeat.ownership_lost
    if heartbeat is not None:
        await heartbeat.stop()
    if lease_lost:
        logger.error(
            "Stopping scrape after heartbeat lease loss job_id=%s run_id=%s reason=%s",
            recovery.job_id,
            recovery.run_id,
            heartbeat.lost_reason if heartbeat is not None else None,
        )
        await discard_unowned_result(recovery)
        return False
    active = False
    if recovery.run_id is not None:
        try:
            active = await recovery.job_store.run_is_active(recovery.job_id, recovery.run_id)
        except Exception as exc:
            logger.warning(
                "Cancellation ownership check unavailable job_id=%s run_id=%s "
                "cancellation_phase=worker_cancel_handler error_type=%s",
                recovery.job_id,
                recovery.run_id,
                type(exc).__name__,
            )
            active = True
    logger.warning(
        "scrape_task cancelled for job_id=%s run_id=%s",
        recovery.job_id,
        recovery.run_id,
    )
    await discard_unowned_result(recovery)
    if not active:
        logger.info(
            "Cooperative worker cancellation completed job_id=%s run_id=%s "
            "cancellation_checkpoint=task_cancel_handler "
            "recovery_action=skip_failed_finalization",
            recovery.job_id,
            recovery.run_id,
        )
        return True
    with suppress(asyncio.CancelledError):
        await await_cleanup(handle_execution_crash(recovery))
    return True


async def handle_budget_exhaustion(
    recovery: RunRecovery,
    context: JobExecutionContext,
    error: BudgetExceeded,
) -> bool:
    """Persist a controlled, queryable failed outcome for any hard run limit."""
    job_id = recovery.job_id
    run_id = context.run_id
    try:
        await context.activity.checkpoint("before_budget_failure_persistence")
    except RunOwnershipError:
        await discard_unowned_result(recovery)
        return False
    details = BudgetErrorDetails(
        limit_name=error.limit_name.value,
        configured_limit=error.configured_limit,
        observed_amount=error.observed_amount,
    )
    message = str(error)
    logger.error(
        "Run budget exceeded job_id=%s run_id=%s limit_name=%s "
        "configured_limit=%s observed_amount=%s",
        job_id,
        run_id,
        error.limit_name.value,
        error.configured_limit,
        error.observed_amount,
    )
    budget_record = build_error_record(
        job_id,
        run_id,
        context.config.project,
        "",
        0,
        ErrorType.budget_exceeded,
        None,
        "service_budget",
        ActionTaken.fail,
        error_message=message,
        budget=details,
    )
    try:
        await context.activity.checkpoint("before_budget_error_flush")
        await recovery.error_store.log_error(budget_record)
    except RunOwnershipError:
        await discard_unowned_result(recovery)
        return False
    except Exception as exc:
        logger.error(
            "Failed to persist budget error job_id=%s run_id=%s error_type=%s",
            job_id,
            run_id,
            type(exc).__name__,
        )

    completed_at = recovery.now_fn()
    output_data: dict[str, Any] = {
        "project": context.config.project,
        "name": context.config.name,
        "job_id": job_id,
        "status": JobStatus.failed.value,
        "completed_at": completed_at.isoformat(),
        "errors": [message],
        "targets": [],
        "budget_error": details.model_dump(mode="json"),
        "run_budget": context.budget.snapshot(),
        "results": [] if context.config.output.group_by == GroupBy.merge else {},
    }
    annotate_run_output(output_data, context)
    save_meta: SaveResultMeta | None = None
    try:
        await context.activity.checkpoint("before_budget_result_persistence")
        save_meta = await save_run_result(
            job_id=job_id,
            run_id=run_id,
            config_hash=context.config_hash,
            result_store=recovery.result_store,
            output_data=output_data,
            final_status=JobStatus.failed,
            record_count=0,
            max_serialized_bytes=context.budget.max_serialized_result_bytes,
        )
        await context.activity.checkpoint("after_budget_result_persistence")
    except RunOwnershipError:
        await discard_unowned_result(recovery)
        return False
    except Exception as exc:
        logger.error(
            "Failed to persist terminal budget result job_id=%s run_id=%s "
            "error_type=%s",
            job_id,
            run_id,
            type(exc).__name__,
        )

    if recovery.heartbeat is not None:
        try:
            recovery.heartbeat.ensure_owned()
        except RunHeartbeatLeaseLost:
            await recovery.heartbeat.stop()
            await discard_unowned_result(recovery)
            return False
        await recovery.heartbeat.stop()

    error_count = await error_count_snapshot(recovery)
    try:
        webhook_delivery = await finalize_owned_terminal_run(
            context=context,
            job_store=recovery.job_store,
            status=JobStatus.failed,
            record_count=0,
            error_count=error_count,
            completed_at=completed_at,
            result_path=save_meta.file_path if save_meta is not None else None,
            result_count=save_meta.record_count if save_meta is not None else 0,
        )
    except RunOwnershipError:
        logger.info(
            "Budget finalization rejected job_id=%s run_id=%s ownership_outcome=lost",
            job_id,
            run_id,
        )
        await discard_unowned_result(recovery)
        return False

    await dispatch_webhook(
        webhook_dispatcher=recovery.webhook_dispatcher,
        delivery=webhook_delivery,
    )
    return True
