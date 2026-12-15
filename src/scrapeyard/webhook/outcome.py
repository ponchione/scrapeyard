"""Outbox attempt outcome persistence, exhaustion checks, and dead-letter logging."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from scrapeyard.common.dt import as_utc
from scrapeyard.runtime.metrics import RETRIES, WEBHOOK_DELIVERIES, mark_last_success
from scrapeyard.storage.protocols import WebhookOutboxStore
from scrapeyard.storage.webhook_outbox import WebhookFailureReason
from scrapeyard.webhook.types import (
    QueuedWebhookDelivery,
    WebhookDispatchReason,
    WebhookDispatchResult,
    WebhookDispatchStatus,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry, backoff, and lifetime limits for persisted webhook deliveries."""

    backoff_base: float
    backoff_max: float
    max_attempts: int
    max_age_seconds: int

    def backoff_delay(self, attempt_index: int) -> float:
        """Return capped exponential delay for a zero-based attempt index."""

        # Past 2**62 the delay is the cap anyway, and a larger power overflows a float.
        return float(min(self.backoff_base * (2 ** min(attempt_index, 62)), self.backoff_max))

    def delivery_deadline(self, delivery: QueuedWebhookDelivery) -> datetime:
        return as_utc(delivery.created_at) + timedelta(seconds=self.max_age_seconds)

    def delivery_age_seconds(self, delivery: QueuedWebhookDelivery, now: datetime) -> float:
        return max(0.0, (as_utc(now) - as_utc(delivery.created_at)).total_seconds())


def terminal_reason(reason: WebhookDispatchReason | None) -> WebhookFailureReason:
    if reason is WebhookDispatchReason.permanent_http_response:
        return WebhookFailureReason.permanent_http_response
    if reason is WebhookDispatchReason.unsafe_url:
        return WebhookFailureReason.unsafe_url
    return WebhookFailureReason.non_retryable_failure


async def log_startup_backlog(
    outbox_store: WebhookOutboxStore,
    *,
    dispatch_concurrency: int,
    dispatch_batch_size: int,
) -> None:
    try:
        summary = await outbox_store.summarize()
    except Exception as exc:
        logger.error(
            "Webhook dispatcher startup summary unavailable "
            "error_type=%s recovery_action=coordinator_retry",
            type(exc).__name__,
        )
        return
    logger.info(
        "Webhook dispatcher startup backlog "
        "pending_count=%s delivered_count=%s failed_count=%s "
        "oldest_pending_age_seconds=%s pending_attempts_min=%s "
        "pending_attempts_max=%s pending_attempts_total=%s "
        "dispatch_concurrency=%s dispatch_batch_size=%s "
        "recovery_action=start_bounded_workers",
        summary.pending,
        summary.delivered,
        summary.failed,
        summary.oldest_pending_age_seconds,
        summary.pending_attempts_min,
        summary.pending_attempts_max,
        summary.pending_attempts_total,
        dispatch_concurrency,
        dispatch_batch_size,
    )


def log_dead_letter(
    delivery: QueuedWebhookDelivery,
    failed_at: datetime,
    reason: WebhookFailureReason,
    policy: RetryPolicy,
) -> None:
    level = logger.warning
    message = "Webhook permanent failure/dead-letter"
    if reason is WebhookFailureReason.attempt_exhausted:
        level = logger.error
        message = "Webhook attempt exhaustion"
    elif reason is WebhookFailureReason.age_exhausted:
        level = logger.error
        message = "Webhook age exhaustion"
    log_delivery_event(
        level,
        message,
        delivery,
        now=failed_at,
        policy=policy,
        reason_code=reason.value,
        recovery_action="retain_dead_letter",
    )


def log_delivery_event(
    level: Callable[..., None],
    message: str,
    delivery: QueuedWebhookDelivery,
    *,
    now: datetime,
    policy: RetryPolicy,
    reason_code: str | None,
    recovery_action: str,
    extra_fmt: str = "",
    extra_args: tuple[object, ...] = (),
) -> None:
    suffix = f" {extra_fmt}" if extra_fmt else ""
    level(
        "%s delivery_id=%s job_id=%s run_id=%s event=%s "
        "attempt_count=%s max_attempts=%s delivery_age_seconds=%.3f "
        "max_age_seconds=%s reason_code=%s recovery_action=%s" + suffix,
        message,
        delivery.delivery_id,
        delivery.job_id,
        delivery.run_id,
        delivery.event,
        delivery.attempts,
        policy.max_attempts,
        policy.delivery_age_seconds(delivery, now),
        policy.max_age_seconds,
        reason_code,
        recovery_action,
        *extra_args,
    )


async def fail_delivery(
    outbox_store: WebhookOutboxStore,
    delivery: QueuedWebhookDelivery,
    *,
    failed_at: datetime,
    reason: WebhookFailureReason,
    last_error: str,
    policy: RetryPolicy,
) -> None:
    transitioned = await outbox_store.mark_failed(
        delivery.delivery_id,
        failed_at=failed_at,
        reason=reason,
        last_error=last_error,
        expected_attempts=delivery.attempts,
    )
    if transitioned:
        log_dead_letter(delivery, failed_at, reason, policy)


async def fail_if_exhausted(
    outbox_store: WebhookOutboxStore,
    delivery: QueuedWebhookDelivery,
    *,
    now: datetime,
    policy: RetryPolicy,
) -> bool:
    reason: WebhookFailureReason | None = None
    error = "Webhook delivery exhausted"
    if delivery.attempts >= policy.max_attempts:
        reason = WebhookFailureReason.attempt_exhausted
        error = "Maximum total webhook delivery attempts reached"
    elif as_utc(now) >= policy.delivery_deadline(delivery):
        reason = WebhookFailureReason.age_exhausted
        error = "Maximum webhook delivery age reached"
    if reason is None:
        return False
    await fail_delivery(
        outbox_store,
        delivery,
        failed_at=now,
        reason=reason,
        last_error=error,
        policy=policy,
    )
    return True


async def persist_attempt_outcome(
    outbox_store: WebhookOutboxStore,
    reserved: QueuedWebhookDelivery,
    result: WebhookDispatchResult,
    *,
    policy: RetryPolicy,
    now_fn: Callable[[], datetime],
) -> None:
    completed_at = now_fn()
    reason_code = None if result.reason_code is None else result.reason_code.value
    log_delivery_event(
        logger.info,
        "Webhook attempt completed",
        reserved,
        now=completed_at,
        policy=policy,
        reason_code=reason_code,
        recovery_action="persist_outcome",
        extra_fmt="outcome=%s",
        extra_args=(result.status.value,),
    )
    WEBHOOK_DELIVERIES.labels(result.status.value).inc()

    if result.status is WebhookDispatchStatus.delivered:
        transitioned = await outbox_store.mark_delivered(
            reserved.delivery_id,
            delivered_at=completed_at,
            expected_attempts=reserved.attempts,
        )
        if transitioned:
            mark_last_success("webhook")
        return

    if result.status is WebhookDispatchStatus.permanent_failed:
        await fail_delivery(
            outbox_store,
            reserved,
            failed_at=completed_at,
            reason=terminal_reason(result.reason_code),
            last_error=result.last_error or "Non-retryable webhook failure",
            policy=policy,
        )
        return

    completed_at_utc = as_utc(completed_at)
    deadline = policy.delivery_deadline(reserved)
    delay = max(
        policy.backoff_delay(max(reserved.attempts - 1, 0)),
        result.retry_after_seconds or 0.0,
    )
    remaining_seconds = (deadline - completed_at_utc).total_seconds()
    exhaustion: tuple[WebhookFailureReason, str] | None = None
    if reserved.attempts >= policy.max_attempts:
        exhaustion = (
            WebhookFailureReason.attempt_exhausted,
            "Maximum total webhook delivery attempts reached",
        )
    elif completed_at_utc >= deadline:
        exhaustion = (
            WebhookFailureReason.age_exhausted,
            "Maximum webhook delivery age reached after retryable failure",
        )
    elif delay >= remaining_seconds:
        exhaustion = (
            WebhookFailureReason.age_exhausted,
            "Next retry cannot occur before maximum delivery age",
        )
    if exhaustion is not None:
        reason, error_message = exhaustion
        await fail_delivery(
            outbox_store,
            reserved,
            failed_at=completed_at,
            reason=reason,
            last_error=error_message,
            policy=policy,
        )
        return
    retry_at = completed_at + timedelta(seconds=delay)

    transitioned = await outbox_store.mark_retryable_failure(
        reserved.delivery_id,
        attempted_at=completed_at,
        next_attempt_at=retry_at,
        last_error=result.last_error or "Retryable webhook delivery failure",
        expected_attempts=reserved.attempts,
    )
    if transitioned:
        RETRIES.labels("webhook", "scheduled").inc()
        log_delivery_event(
            logger.info,
            "Webhook retry scheduled",
            reserved,
            now=completed_at,
            policy=policy,
            reason_code=reason_code,
            recovery_action="wait_for_due_time",
            extra_fmt="retry_delay_seconds=%.3f",
            extra_args=(delay,),
        )
