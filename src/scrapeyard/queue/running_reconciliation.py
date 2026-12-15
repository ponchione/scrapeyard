"""Periodic repair for stale running ownership and terminal webhook intent."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from scrapeyard.common.time import utc_now
from scrapeyard.queue.reconciliation import start_periodic_loop
from scrapeyard.queue.terminal_reconciliation import (
    TerminalIntentReconciliationError,
    TerminalIntentReconciliationSummary,
    reconcile_terminal_webhook_intents,
)
from scrapeyard.runtime.background import BackgroundLoopMonitor
from scrapeyard.storage.protocols import JobStore, ResultStore
from scrapeyard.storage.types import RunRecovery as StaleRunRecovery
from scrapeyard.webhook.dispatcher import WebhookNotifier

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunningReconciliationSummary:
    recovered: int
    terminal_intents: TerminalIntentReconciliationSummary


async def recover_stale_running_batch(
    *,
    job_store: JobStore,
    heartbeat_timeout_seconds: int,
    batch_size: int,
    recovered_at: datetime | None = None,
    log: logging.Logger = logger,
) -> list[StaleRunRecovery]:
    """Recover one bounded stale-running batch and log each repaired run."""
    effective_recovered_at = recovered_at or utc_now()
    cutoff = effective_recovered_at - timedelta(seconds=heartbeat_timeout_seconds)
    recoveries = await job_store.recover_stale_running_jobs(
        cutoff,
        effective_recovered_at,
        limit=batch_size,
    )
    for recovery in recoveries:
        log.warning(
            "Recovered running state job_id=%s run_id=%s last_heartbeat=%s "
            "timeout_seconds=%s recovery_action=%s",
            recovery.job_id,
            recovery.run_id,
            (
                recovery.last_heartbeat_at.isoformat()
                if recovery.last_heartbeat_at is not None
                else None
            ),
            heartbeat_timeout_seconds,
            recovery.action,
        )
    return recoveries


async def reconcile_stale_running_jobs(
    *,
    job_store: JobStore,
    result_store: ResultStore,
    heartbeat_timeout_seconds: int,
    batch_size: int,
    webhook_notifier: WebhookNotifier | None = None,
    now: datetime | None = None,
) -> RunningReconciliationSummary:
    """Recover one bounded stale-running batch and repair terminal intent."""

    recoveries = await recover_stale_running_batch(
        job_store=job_store,
        heartbeat_timeout_seconds=heartbeat_timeout_seconds,
        batch_size=batch_size,
        recovered_at=now,
    )

    try:
        terminal = await reconcile_terminal_webhook_intents(
            job_store=job_store,
            result_store=result_store,
            batch_size=batch_size,
        )
    except TerminalIntentReconciliationError as exc:
        if webhook_notifier is not None and exc.summary.repaired > 0:
            await webhook_notifier.notify()
        raise
    if webhook_notifier is not None and terminal.repaired > 0:
        await webhook_notifier.notify()
    logger.info(
        "Running reconciliation finished recovered_count=%s "
        "terminal_inspected_count=%s terminal_repaired_count=%s",
        len(recoveries),
        terminal.inspected,
        terminal.repaired,
    )
    return RunningReconciliationSummary(
        recovered=len(recoveries),
        terminal_intents=terminal,
    )


def start_running_reconciliation_loop(
    *,
    job_store: JobStore,
    result_store: ResultStore,
    heartbeat_timeout_seconds: int,
    interval_seconds: float,
    batch_size: int,
    webhook_notifier: WebhookNotifier | None = None,
    monitor: BackgroundLoopMonitor | None = None,
) -> asyncio.Task[None]:
    """Start bounded stale-running recovery under interval-aware supervision."""

    async def _step() -> None:
        await reconcile_stale_running_jobs(
            job_store=job_store,
            result_store=result_store,
            heartbeat_timeout_seconds=heartbeat_timeout_seconds,
            batch_size=batch_size,
            webhook_notifier=webhook_notifier,
        )

    return start_periodic_loop(
        service_name="running_reconciliation",
        task_name="scrapeyard-running-reconciliation",
        interval_seconds=interval_seconds,
        step=_step,
        failure_message="Periodic running reconciliation failed; retrying next interval",
        log=logger,
        monitor=monitor,
    )
