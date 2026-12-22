"""Periodic cleanup of expired scrape results."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, TypeVar

from scrapeyard.common.settings import get_settings
from scrapeyard.common.time import utc_now
from scrapeyard.runtime.background import BackgroundLoopMonitor
from scrapeyard.runtime.metrics import (
    CLEANUP_ARTIFACT_FINDINGS,
    CLEANUP_BYTES,
    CLEANUP_HISTORY_FAILURES,
    CLEANUP_ITEMS,
    CLEANUP_RUNS,
)
from scrapeyard.storage.protocols import ErrorStore, JobStore, ResultStore, WebhookOutboxStore
from scrapeyard.storage.types import (
    RECONCILIATION_COUNT_FIELDS,
    DeletionFinalizationAction,
    DeletionReservationAction,
    ResultReconciliationReport,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

_DEFAULT_INTERVAL_HOURS = 6
_DEFAULT_CYCLE_MAX_ITEMS_PER_PHASE = 10_000
_DEFAULT_CYCLE_MAX_SECONDS = 60.0
_LOGGED_ARTIFACT_FAILURES = 10


@dataclass(frozen=True, slots=True)
class CleanupCycleOutcome:
    """Result used by the loop to choose normal cadence or prompt catch-up."""

    saturated: bool
    processed_items: int


class _CleanupCycleBudget:
    """Bound each phase independently while sharing one elapsed-time ceiling."""

    def __init__(
        self,
        *,
        max_items_per_phase: int,
        max_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        if max_items_per_phase < 1:
            raise ValueError("Cleanup cycle item budget must be positive")
        if max_seconds <= 0:
            raise ValueError("Cleanup cycle time budget must be positive")
        self.max_items_per_phase = max_items_per_phase
        self.max_seconds = max_seconds
        self._clock = clock
        self._started = clock()
        self._phase_items: dict[str, int] = {}
        self.saturated = False

    @property
    def deadline(self) -> float:
        """Return the absolute monotonic deadline shared with storage work."""

        return self._started + self.max_seconds

    @property
    def processed_items(self) -> int:
        return sum(self._phase_items.values())

    def next_limit(self, phase: str, batch_size: int) -> int:
        if batch_size < 1:
            raise ValueError("Cleanup batch size must be positive")
        if self._clock() >= self.deadline:
            self.saturated = True
            return 0
        remaining = self.max_items_per_phase - self._phase_items.get(phase, 0)
        if remaining <= 0:
            self.saturated = True
            return 0
        return min(batch_size, remaining)

    def record(
        self,
        phase: str,
        count: int,
        *,
        limit: int,
        has_more: bool | None = None,
    ) -> bool:
        if count < 0 or count > limit:
            raise RuntimeError(
                f"Cleanup phase {phase!r} returned invalid count {count} for limit {limit}"
            )
        self._phase_items[phase] = self._phase_items.get(phase, 0) + count
        if count < limit:
            if has_more:
                if self._clock() >= self.deadline:
                    self.saturated = True
                    return False
                raise RuntimeError(
                    f"Cleanup phase {phase!r} reported more work after a short page"
                )
            return False
        if has_more is False:
            return False
        if self.next_limit(phase, limit) == 0:
            self.saturated = True
            return False
        return True


async def _drain_artifact_reconciliation(
    *,
    result_store: ResultStore,
    grace_seconds: int,
    dry_run: bool,
    now: datetime | None,
    batch_size: int,
    cycle: _CleanupCycleBudget,
) -> ResultReconciliationReport:
    """Drain independent durable artifact cursors within their phase budgets."""

    aggregate = ResultReconciliationReport(dry_run=dry_run)
    metadata_pending = True
    filesystem_pending = True
    while metadata_pending or filesystem_pending:
        metadata_limit = (
            cycle.next_limit("artifact_metadata", batch_size)
            if metadata_pending
            else 0
        )
        filesystem_limit = (
            cycle.next_limit("artifact_filesystem", batch_size)
            if filesystem_pending
            else 0
        )
        if not metadata_limit and not filesystem_limit:
            break
        page = await result_store.reconcile_artifacts(
            grace_seconds=grace_seconds,
            dry_run=dry_run,
            now=now,
            batch_size=batch_size,
            metadata_scan_limit=metadata_limit,
            filesystem_scan_limit=filesystem_limit,
            deadline=cycle.deadline,
        )
        aggregate = aggregate.merged_with(
            page,
            metadata_scanned=bool(metadata_limit),
            filesystem_scanned=bool(filesystem_limit),
        )
        if metadata_limit:
            metadata_pending = not page.metadata_scan_exhausted
            cycle.record(
                "artifact_metadata",
                page.metadata_rows_inspected,
                limit=metadata_limit,
                has_more=metadata_pending,
            )
        if filesystem_limit:
            filesystem_pending = not page.filesystem_scan_exhausted
            cycle.record(
                "artifact_filesystem",
                page.filesystem_entries_inspected,
                limit=filesystem_limit,
                has_more=filesystem_pending,
            )
    return replace(
        aggregate,
        metadata_scan_exhausted=not metadata_pending,
        filesystem_scan_exhausted=not filesystem_pending,
    )


class CleanupIncompleteError(RuntimeError):
    """Raised after independent cleanup phases run when one or more failed."""

    def __init__(self, phases: list[str]) -> None:
        self.phases = tuple(phases)
        super().__init__(f"cleanup phases failed: {', '.join(phases)}")


@dataclass(frozen=True, slots=True)
class HistoryRetentionPolicy:
    """Bounded durable-history retention settings for one cleanup pass."""

    adhoc_job_retention_days: int
    scheduled_run_retention_days: int
    scheduled_run_retention_count: int
    error_retention_days: int
    webhook_tombstone_retention_days: int
    adhoc_job_batch_size: int
    scheduled_run_batch_size: int
    error_batch_size: int


@dataclass(frozen=True, slots=True)
class CleanupConfig:
    """Typed retention windows, batch sizes, and cycle budgets for one cleanup pass."""

    retention_days: int
    max_results_per_job: int
    webhook_delivered_retention_days: int | None = None
    webhook_failed_retention_days: int | None = None
    webhook_cleanup_batch_size: int = 100
    result_cleanup_batch_size: int = 500
    orphan_grace_seconds: int = 86400
    reconciliation_dry_run: bool = True
    idempotency_cleanup_batch_size: int = 1000
    history_policy: HistoryRetentionPolicy | None = None
    cycle_max_items_per_phase: int = _DEFAULT_CYCLE_MAX_ITEMS_PER_PHASE
    cycle_max_seconds: float = _DEFAULT_CYCLE_MAX_SECONDS

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        include_webhook: bool,
        include_idempotency: bool,
        include_history: bool,
    ) -> CleanupConfig:
        history_policy = (
            HistoryRetentionPolicy(
                adhoc_job_retention_days=settings.history_adhoc_job_retention_days,
                scheduled_run_retention_days=settings.history_scheduled_run_retention_days,
                scheduled_run_retention_count=settings.history_scheduled_run_retention_count,
                error_retention_days=settings.history_error_retention_days,
                webhook_tombstone_retention_days=settings.history_webhook_tombstone_retention_days,
                adhoc_job_batch_size=settings.history_adhoc_job_cleanup_batch_size,
                scheduled_run_batch_size=settings.history_scheduled_run_cleanup_batch_size,
                error_batch_size=settings.history_error_cleanup_batch_size,
            )
            if include_history
            else None
        )
        return cls(
            retention_days=settings.storage_retention_days,
            max_results_per_job=settings.storage_max_results_per_job,
            webhook_delivered_retention_days=(
                settings.webhook_delivered_retention_days if include_webhook else None
            ),
            webhook_failed_retention_days=(
                settings.webhook_failed_retention_days if include_webhook else None
            ),
            webhook_cleanup_batch_size=(
                settings.webhook_dispatch_batch_size if include_webhook else 100
            ),
            result_cleanup_batch_size=settings.storage_cleanup_batch_size,
            orphan_grace_seconds=settings.storage_orphan_grace_seconds,
            reconciliation_dry_run=settings.storage_reconciliation_dry_run,
            idempotency_cleanup_batch_size=(
                settings.idempotency_cleanup_batch_size if include_idempotency else 1000
            ),
            history_policy=history_policy,
            cycle_max_items_per_phase=settings.storage_cleanup_cycle_max_items_per_phase,
            cycle_max_seconds=settings.storage_cleanup_cycle_max_seconds,
        )


def _history_failure(failed_phases: list[str], phase: str, exc: Exception) -> None:
    failed_phases.append(phase)
    CLEANUP_HISTORY_FAILURES.labels(phase).inc()
    logger.error(
        "Durable history cleanup failed phase=%s error_type=%s "
        "recovery_action=resume_next_cleanup_pass",
        phase,
        type(exc).__name__,
    )


async def _run_count_phase(
    *,
    phase: str,
    failure_phase: str,
    batch_size: int,
    cycle: _CleanupCycleBudget,
    failed_phases: list[str],
    operation: Callable[[int], Awaitable[int]],
    error_label: str | None = None,
    is_history: bool = False,
    on_complete: Callable[[int], None] | None = None,
) -> None:
    try:
        total = 0
        while limit := cycle.next_limit(phase, batch_size):
            count = await operation(limit)
            total += count
            if not cycle.record(phase, count, limit=limit):
                break
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_history:
            _history_failure(failed_phases, failure_phase, exc)
        else:
            failed_phases.append(failure_phase)
            logger.error(
                "%s failed error_type=%s recovery_action=retry_next_cleanup_pass",
                error_label,
                type(exc).__name__,
            )
    else:
        if total:
            CLEANUP_ITEMS.labels(phase).inc(total)
        if on_complete is not None:
            on_complete(total)


async def _drain_history_candidates(
    *,
    candidate_phase: str,
    selection_failure_phase: str,
    error_phase: str,
    error_metric: str,
    error_failure_phase: str,
    finalize_failure_phase: str,
    candidate_batch_size: int,
    error_batch_size: int,
    cycle: _CleanupCycleBudget,
    failed_phases: list[str],
    select_batch: Callable[[int], Awaitable[Sequence[_T]]],
    delete_errors: Callable[[_T, int], Awaitable[tuple[int, bool]]],
    finalize_item: Callable[[_T], Awaitable[bool]],
    before_errors: Callable[[_T], Awaitable[bool]] | None = None,
) -> None:
    while limit := cycle.next_limit(candidate_phase, candidate_batch_size):
        try:
            candidates = await select_batch(limit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _history_failure(failed_phases, selection_failure_phase, exc)
            break
        selection_full = cycle.record(candidate_phase, len(candidates), limit=limit)
        retry_pending = False
        made_progress = False
        for item in candidates:
            try:
                error_limit = cycle.next_limit(error_phase, error_batch_size)
                if not error_limit:
                    retry_pending = True
                    break
                if before_errors is not None and not await before_errors(item):
                    continue
                errors_deleted, errors_remain = await delete_errors(item, error_limit)
                cycle.record(error_phase, errors_deleted, limit=error_limit)
                if errors_deleted:
                    made_progress = True
                    CLEANUP_ITEMS.labels(error_metric).inc(errors_deleted)
                if errors_remain:
                    retry_pending = True
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _history_failure(failed_phases, error_failure_phase, exc)
                continue
            try:
                if await finalize_item(item):
                    made_progress = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _history_failure(failed_phases, finalize_failure_phase, exc)
        if not selection_full and not (retry_pending and made_progress):
            break


async def _cleanup_durable_history(
    *,
    job_store: JobStore,
    error_store: ErrorStore,
    policy: HistoryRetentionPolicy,
    observed_at: datetime,
    cycle: _CleanupCycleBudget,
) -> list[str]:
    """Drain retry-safe history batches within per-phase cycle budgets."""

    failed_phases: list[str] = []
    tombstone_before = observed_at - timedelta(days=policy.webhook_tombstone_retention_days)
    errors_before = observed_at - timedelta(days=policy.error_retention_days)
    adhoc_before = observed_at - timedelta(days=policy.adhoc_job_retention_days)
    scheduled_before = observed_at - timedelta(days=policy.scheduled_run_retention_days)

    await _run_count_phase(
        phase="expired_errors",
        failure_phase="error_retention",
        batch_size=policy.error_batch_size,
        cycle=cycle,
        failed_phases=failed_phases,
        operation=lambda limit: error_store.delete_expired_errors(errors_before, limit=limit),
        is_history=True,
    )

    async def reserve_adhoc(job_id: str) -> bool:
        reservation = await job_store.reserve_job_deletion(
            job_id, delete_results=False, requested_at=observed_at
        )
        return reservation.action in {
            DeletionReservationAction.created,
            DeletionReservationAction.resumed,
        }

    async def finalize_adhoc(job_id: str) -> bool:
        finalized = await job_store.finalize_job_deletion(
            job_id,
            delete_results=False,
            preserve_idempotency_after=observed_at,
        )
        if finalized is DeletionFinalizationAction.unexpired_idempotency_conflict:
            logger.info(
                "Ad-hoc history deletion deferred for live idempotency reservation "
                "job_id=%s recovery_action=retry_after_idempotency_expiry",
                job_id,
            )
            return False
        if finalized not in {
            DeletionFinalizationAction.deleted,
            DeletionFinalizationAction.missing,
        }:
            raise RuntimeError(f"Ad-hoc history finalization returned {finalized.value}")
        if finalized is DeletionFinalizationAction.deleted:
            CLEANUP_ITEMS.labels("adhoc_jobs").inc()
        return True

    await _drain_history_candidates(
        candidate_phase="adhoc_candidates",
        selection_failure_phase="adhoc_selection",
        error_phase="adhoc_job_errors",
        error_metric="job_errors",
        error_failure_phase="adhoc_errors",
        finalize_failure_phase="adhoc_finalization",
        candidate_batch_size=policy.adhoc_job_batch_size,
        error_batch_size=policy.error_batch_size,
        cycle=cycle,
        failed_phases=failed_phases,
        select_batch=lambda limit: job_store.list_adhoc_jobs_for_retention(
            adhoc_before,
            idempotency_observed_at=observed_at,
            tombstone_expired_before=tombstone_before,
            limit=limit,
        ),
        before_errors=reserve_adhoc,
        delete_errors=lambda job_id, limit: error_store.delete_errors_for_job_batch(
            job_id, limit=limit
        ),
        finalize_item=finalize_adhoc,
    )

    async def prune_scheduled(item: tuple[str, str]) -> bool:
        job_id, run_id = item
        pruned = await job_store.prune_scheduled_run_for_retention(
            job_id,
            run_id,
            expired_before=scheduled_before,
            tombstone_expired_before=tombstone_before,
            max_runs_per_job=policy.scheduled_run_retention_count,
        )
        if pruned.pruned:
            CLEANUP_ITEMS.labels("scheduled_runs").inc()
            if pruned.webhook_tombstones_deleted:
                CLEANUP_ITEMS.labels("webhook_tombstones").inc(pruned.webhook_tombstones_deleted)
        return pruned.pruned

    await _drain_history_candidates(
        candidate_phase="scheduled_candidates",
        selection_failure_phase="scheduled_selection",
        error_phase="scheduled_run_errors",
        error_metric="run_errors",
        error_failure_phase="scheduled_errors",
        finalize_failure_phase="scheduled_pruning",
        candidate_batch_size=policy.scheduled_run_batch_size,
        error_batch_size=policy.error_batch_size,
        cycle=cycle,
        failed_phases=failed_phases,
        select_batch=lambda limit: job_store.list_scheduled_runs_for_retention(
            scheduled_before,
            tombstone_expired_before=tombstone_before,
            max_runs_per_job=policy.scheduled_run_retention_count,
            limit=limit,
        ),
        delete_errors=lambda item, limit: error_store.delete_errors_for_run_batch(
            item[1], limit=limit
        ),
        finalize_item=prune_scheduled,
    )
    return failed_phases


async def _cleanup_artifact_reconciliation(
    result_store: ResultStore,
    config: CleanupConfig,
    cycle: _CleanupCycleBudget,
    failed_phases: list[str],
    *,
    now: datetime | None,
) -> None:
    try:
        reconciliation = await _drain_artifact_reconciliation(
            result_store=result_store,
            grace_seconds=config.orphan_grace_seconds,
            dry_run=config.reconciliation_dry_run,
            now=now,
            batch_size=config.result_cleanup_batch_size,
            cycle=cycle,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failed_phases.append("artifact_reconciliation")
        logger.error(
            "Result artifact reconciliation failed error_type=%s "
            "recovery_action=retry_next_cleanup_pass",
            type(exc).__name__,
        )
        return

    _record_artifact_reconciliation_report(reconciliation, failed_phases)


def _record_artifact_reconciliation_report(
    reconciliation: ResultReconciliationReport,
    failed_phases: list[str],
) -> None:
    artifact_findings = {
        "missing": reconciliation.missing_result_files,
        "corrupt": reconciliation.corrupt_result_files,
        "unreadable": reconciliation.unreadable_result_files,
        "unsafe": reconciliation.unsafe_metadata_paths,
    }
    for kind, count in artifact_findings.items():
        if count:
            CLEANUP_ARTIFACT_FINDINGS.labels(kind).inc(count)
    if reconciliation.artifact_failures:
        logger.warning(
            "Result artifact validation found retained-result integrity failures "
            "missing=%s corrupt=%s unreadable=%s unsafe=%s first=%s "
            "recovery_action=restore_artifact_or_delete_metadata_or_accept_loss",
            artifact_findings["missing"],
            artifact_findings["corrupt"],
            artifact_findings["unreadable"],
            artifact_findings["unsafe"],
            ",".join(
                f"{failure.job_id}/{failure.run_id}:{failure.kind.value}"
                for failure in reconciliation.artifact_failures[:_LOGGED_ARTIFACT_FAILURES]
            ),
        )
    if reconciliation.operation_failures:
        failed_phases.append("artifact_reconciliation")
        logger.error(
            "Result artifact reconciliation completed with operation "
            "failures failure_count=%s recovery_action="
            "retry_failures_next_cleanup_pass",
            len(reconciliation.operation_failures),
        )
    for label, count in (
        ("artifact_directories", reconciliation.directories_removed),
        ("artifact_files", reconciliation.files_removed),
        ("artifact_metadata_inspected", reconciliation.metadata_rows_inspected),
        ("artifact_filesystem_inspected", reconciliation.filesystem_entries_inspected),
    ):
        if count:
            CLEANUP_ITEMS.labels(label).inc(count)
    if reconciliation.removed_bytes:
        CLEANUP_BYTES.inc(reconciliation.removed_bytes)
    counts_summary = " ".join(
        f"{field_name}={getattr(reconciliation, field_name)}"
        for field_name in RECONCILIATION_COUNT_FIELDS
    )
    logger.info(
        "Result artifact reconciliation complete dry_run=%s %s "
        "failure_count=%s artifact_error_types=%s operation_error_types=%s "
        "metadata_scan_exhausted=%s filesystem_scan_exhausted=%s has_more=%s "
        "recovery_action=retry_failures_next_cleanup_pass",
        reconciliation.dry_run,
        counts_summary,
        reconciliation.failure_count,
        ",".join(
            sorted(
                {
                    failure.error_type
                    for failure in reconciliation.artifact_failures
                    if failure.error_type is not None
                }
            )
        )
        or "none",
        ",".join(sorted({failure.error_type for failure in reconciliation.operation_failures}))
        or "none",
        reconciliation.metadata_scan_exhausted,
        reconciliation.filesystem_scan_exhausted,
        reconciliation.has_more,
    )


async def _cleanup_webhook_retention(
    webhook_outbox_store: WebhookOutboxStore,
    config: CleanupConfig,
    observed_at: datetime,
    cycle: _CleanupCycleBudget,
    failed_phases: list[str],
) -> None:
    if (
        config.webhook_delivered_retention_days is None
        or config.webhook_failed_retention_days is None
    ):
        raise ValueError("Webhook retention windows are required for outbox cleanup")

    delivered_before = observed_at - timedelta(days=config.webhook_delivered_retention_days)
    failed_before = observed_at - timedelta(days=config.webhook_failed_retention_days)
    delivered_scrubbed = 0
    failed_scrubbed = 0

    async def scrub_batch(limit: int) -> int:
        nonlocal delivered_scrubbed, failed_scrubbed
        summary = await webhook_outbox_store.scrub_terminal_deliveries(
            delivered_before=delivered_before,
            failed_before=failed_before,
            scrubbed_at=observed_at,
            limit=limit,
        )
        delivered_scrubbed += summary.delivered_scrubbed
        failed_scrubbed += summary.failed_scrubbed
        return summary.delivered_scrubbed + summary.failed_scrubbed

    await _run_count_phase(
        phase="webhook_secrets",
        failure_phase="webhook_retention",
        batch_size=config.webhook_cleanup_batch_size,
        cycle=cycle,
        failed_phases=failed_phases,
        operation=scrub_batch,
        error_label="Webhook retention cleanup",
        on_complete=lambda _total: logger.info(
            "Webhook retention cleanup complete delivered_scrubbed_count=%s "
            "failed_scrubbed_count=%s batch_limit=%s "
            "recovery_action=retain_terminal_tombstones",
            delivered_scrubbed,
            failed_scrubbed,
            config.webhook_cleanup_batch_size,
        ),
    )


async def run_cleanup(
    result_store: ResultStore,
    config: CleanupConfig,
    *,
    webhook_outbox_store: WebhookOutboxStore | None = None,
    job_store: JobStore | None = None,
    error_store: ErrorStore | None = None,
    now: datetime | None = None,
) -> CleanupCycleOutcome:
    """Drain bounded retention batches and report whether catch-up remains."""
    cycle = _CleanupCycleBudget(
        max_items_per_phase=config.cycle_max_items_per_phase,
        max_seconds=config.cycle_max_seconds,
        clock=time.monotonic,
    )
    failed_phases: list[str] = []
    await _run_count_phase(
        phase="expired_results",
        failure_phase="expired_result_retention",
        batch_size=config.result_cleanup_batch_size,
        cycle=cycle,
        failed_phases=failed_phases,
        operation=lambda limit: result_store.delete_expired(config.retention_days, limit=limit),
        error_label="Expired result cleanup",
        on_complete=lambda deleted: (
            logger.info("Cleanup removed %d expired result(s)", deleted) if deleted else None
        ),
    )
    await _run_count_phase(
        phase="excess_results",
        failure_phase="per_job_result_retention",
        batch_size=config.result_cleanup_batch_size,
        cycle=cycle,
        failed_phases=failed_phases,
        operation=lambda limit: result_store.prune_excess_per_job(
            config.max_results_per_job, limit=limit
        ),
        error_label="Per-job result cleanup",
        on_complete=lambda pruned: (
            logger.info("Cleanup pruned %d excess result(s) across jobs", pruned)
            if pruned
            else None
        ),
    )
    await _cleanup_artifact_reconciliation(
        result_store,
        config,
        cycle,
        failed_phases,
        now=now,
    )

    observed_at = now or utc_now()
    if job_store is not None:
        await _run_count_phase(
            phase="idempotency_records",
            failure_phase="idempotency_retention",
            batch_size=config.idempotency_cleanup_batch_size,
            cycle=cycle,
            failed_phases=failed_phases,
            operation=lambda limit: job_store.delete_expired_idempotency_records(
                observed_at, limit=limit
            ),
            error_label="Idempotency retention cleanup",
            on_complete=lambda deleted: logger.info(
                "Idempotency retention cleanup complete deleted_count=%s batch_limit=%s",
                deleted,
                config.idempotency_cleanup_batch_size,
            ),
        )

    if webhook_outbox_store is not None:
        await _cleanup_webhook_retention(
            webhook_outbox_store,
            config,
            observed_at,
            cycle,
            failed_phases,
        )

    if (error_store is None) is not (config.history_policy is None):
        raise ValueError("History retention requires both error_store and history_policy")
    if job_store is not None and error_store is not None and config.history_policy is not None:
        failed_phases.extend(
            await _cleanup_durable_history(
                job_store=job_store,
                error_store=error_store,
                policy=config.history_policy,
                observed_at=observed_at,
                cycle=cycle,
            )
        )

    if failed_phases:
        raise CleanupIncompleteError(failed_phases)
    return CleanupCycleOutcome(
        saturated=cycle.saturated,
        processed_items=cycle.processed_items,
    )


def start_cleanup_loop(
    result_store: ResultStore,
    webhook_outbox_store: WebhookOutboxStore | None = None,
    interval_hours: float = _DEFAULT_INTERVAL_HOURS,
    *,
    job_store: JobStore | None = None,
    error_store: ErrorStore | None = None,
    monitor: BackgroundLoopMonitor | None = None,
) -> asyncio.Task[None]:
    """Spawn a background task that periodically runs cleanup.

    Reads settings from :func:`get_settings` on each iteration and delegates all
    storage work to the configured result store.

    Returns the :class:`asyncio.Task` so the caller can cancel it on shutdown.
    """

    async def _loop() -> None:
        while True:
            sleep_seconds = interval_hours * 3600
            try:
                settings = get_settings()
                config = CleanupConfig.from_settings(
                    settings,
                    include_webhook=webhook_outbox_store is not None,
                    include_idempotency=job_store is not None,
                    include_history=job_store is not None and error_store is not None,
                )
                outcome = await run_cleanup(
                    result_store=result_store,
                    config=config,
                    webhook_outbox_store=webhook_outbox_store,
                    job_store=job_store,
                    error_store=error_store,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                CLEANUP_RUNS.labels("failed").inc()
                if monitor is not None:
                    monitor.record_failure(exc)
                logger.exception("Error during result cleanup")
            else:
                CLEANUP_RUNS.labels("success").inc()
                if monitor is not None:
                    monitor.record_success()
                if isinstance(outcome, CleanupCycleOutcome) and outcome.saturated:
                    sleep_seconds = getattr(
                        settings,
                        "storage_cleanup_catchup_delay_seconds",
                        5.0,
                    )
                    logger.info(
                        "Cleanup cycle reached its bounded catch-up budget "
                        "processed_items=%s retry_delay_seconds=%s",
                        outcome.processed_items,
                        sleep_seconds,
                    )
            await asyncio.sleep(sleep_seconds)

    task = asyncio.create_task(_loop(), name="result-cleanup")
    if monitor is not None:
        monitor.bind(task)
    return task
