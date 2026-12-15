"""Tests for result/history/webhook retention cleanup and background cleanup loop."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from scrapeyard.common.settings import ServiceSettings
from scrapeyard.models.job import JobStatus
from scrapeyard.runtime.background import BackgroundLoopMonitor
from scrapeyard.runtime.health import probe_background_service
from scrapeyard.runtime.metrics import CLEANUP_ARTIFACT_FINDINGS
from scrapeyard.storage.cleanup import (
    CleanupConfig,
    CleanupCycleOutcome,
    CleanupIncompleteError,
    HistoryRetentionPolicy,
    run_cleanup,
    start_cleanup_loop,
)
from scrapeyard.storage.types import (
    DeletionFinalizationAction,
    DeletionFinalizationOutcome,
    DeletionReservationAction,
    DeletionReservationOutcome,
    HistoryPruneResult,
    ReconciliationOperationFailure,
    ResultArtifactFailure,
    ResultArtifactFailureKind,
    ResultReconciliationReport,
)
from scrapeyard.storage.webhook_outbox import WebhookRetentionSummary


def _config(**overrides) -> CleanupConfig:
    defaults = {"retention_days": 30, "max_results_per_job": 100}
    defaults.update(overrides)
    return CleanupConfig(**defaults)


def _history_policy() -> HistoryRetentionPolicy:
    return HistoryRetentionPolicy(
        adhoc_job_retention_days=30,
        scheduled_run_retention_days=30,
        scheduled_run_retention_count=100,
        error_retention_days=30,
        webhook_tombstone_retention_days=30,
        adhoc_job_batch_size=10,
        scheduled_run_batch_size=20,
        error_batch_size=25,
    )


def _result_store_mock() -> AsyncMock:
    store = AsyncMock()
    store.delete_expired.return_value = 0
    store.prune_excess_per_job.return_value = 0
    store.reconcile_artifacts.return_value = ResultReconciliationReport(dry_run=True)
    return store


def _history_cleanup_mocks():
    result_store = _result_store_mock()
    job_store = AsyncMock()
    job_store.delete_expired_idempotency_records.return_value = 0
    job_store.list_adhoc_jobs_for_retention.return_value = []
    job_store.list_scheduled_runs_for_retention.return_value = []
    error_store = AsyncMock()
    error_store.delete_expired_errors.return_value = 0
    return result_store, job_store, error_store


@pytest.mark.asyncio
async def test_run_cleanup_drains_repeated_full_result_batches():
    result_store = _result_store_mock()
    result_store.delete_expired.side_effect = [500, 500, 7]

    outcome = await run_cleanup(result_store, _config())

    assert outcome == CleanupCycleOutcome(saturated=False, processed_items=1007)
    assert result_store.delete_expired.await_count == 3


@pytest.mark.asyncio
async def test_run_cleanup_reports_saturation_at_per_phase_cycle_budget():
    result_store = _result_store_mock()
    result_store.delete_expired.return_value = 500

    outcome = await run_cleanup(result_store, _config(cycle_max_items_per_phase=1000))

    assert outcome == CleanupCycleOutcome(saturated=True, processed_items=1000)
    assert result_store.delete_expired.await_count == 2


@pytest.mark.asyncio
async def test_run_cleanup_drains_artifact_backlog_and_scans_independently():
    result_store = _result_store_mock()
    result_store.reconcile_artifacts.side_effect = [
        ResultReconciliationReport(
            dry_run=True,
            metadata_rows_inspected=2,
            filesystem_entries_inspected=2,
            metadata_scan_exhausted=False,
            filesystem_scan_exhausted=False,
        ),
        ResultReconciliationReport(
            dry_run=True,
            metadata_rows_inspected=1,
            filesystem_entries_inspected=1,
        ),
    ]
    outcome = await run_cleanup(result_store, _config(result_cleanup_batch_size=2))
    assert outcome == CleanupCycleOutcome(saturated=False, processed_items=6)
    assert result_store.reconcile_artifacts.await_count == 2

    split_store = _result_store_mock()
    split_store.reconcile_artifacts.side_effect = [
        ResultReconciliationReport(
            dry_run=True,
            metadata_rows_inspected=1,
            filesystem_entries_inspected=2,
            metadata_scan_exhausted=True,
            filesystem_scan_exhausted=False,
        ),
        ResultReconciliationReport(dry_run=True, filesystem_entries_inspected=1),
    ]
    split_outcome = await run_cleanup(split_store, _config(result_cleanup_batch_size=2))
    assert split_outcome == CleanupCycleOutcome(saturated=False, processed_items=4)
    assert split_store.reconcile_artifacts.await_args_list[1].kwargs["metadata_scan_limit"] == 0
    assert split_store.reconcile_artifacts.await_args_list[1].kwargs["filesystem_scan_limit"] == 2


@pytest.mark.asyncio
async def test_run_cleanup_artifact_item_ceiling_marks_cycle_saturated():
    result_store = _result_store_mock()
    result_store.reconcile_artifacts.return_value = ResultReconciliationReport(
        dry_run=True,
        metadata_rows_inspected=2,
        filesystem_entries_inspected=2,
        metadata_scan_exhausted=False,
        filesystem_scan_exhausted=False,
    )

    outcome = await run_cleanup(
        result_store,
        _config(result_cleanup_batch_size=2, cycle_max_items_per_phase=4),
    )

    assert outcome == CleanupCycleOutcome(saturated=True, processed_items=8)
    assert result_store.reconcile_artifacts.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 2])
async def test_run_cleanup_artifact_time_ceiling_marks_cycle_saturated(monkeypatch, count):
    elapsed = 0.0
    result_store = _result_store_mock()

    async def reconcile_page(**_kwargs):
        nonlocal elapsed
        elapsed = 1.0
        return ResultReconciliationReport(
            dry_run=True,
            metadata_rows_inspected=count,
            filesystem_entries_inspected=count,
            metadata_scan_exhausted=False,
            filesystem_scan_exhausted=False,
        )

    result_store.reconcile_artifacts.side_effect = reconcile_page
    monkeypatch.setattr("scrapeyard.storage.cleanup.time.monotonic", lambda: elapsed)

    outcome = await run_cleanup(
        result_store,
        _config(result_cleanup_batch_size=2, cycle_max_seconds=0.5),
    )

    assert outcome == CleanupCycleOutcome(saturated=True, processed_items=2 * count)
    result_store.reconcile_artifacts.assert_awaited_once()
    assert result_store.reconcile_artifacts.await_args.kwargs["deadline"] == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "elapsed"),
    [(0, 0.0), (1, 0.0), (-1, 0.0), (3, 0.0), (-1, 1.0), (3, 1.0)],
)
async def test_cleanup_budget_rejects_invalid_pages(monkeypatch, count, elapsed):
    result_store = _result_store_mock()
    clock = [0.0]

    async def reconcile_page(**_kwargs):
        clock[0] = elapsed
        return ResultReconciliationReport(
            dry_run=True,
            metadata_rows_inspected=count,
            metadata_scan_exhausted=False,
            filesystem_scan_exhausted=True,
        )

    result_store.reconcile_artifacts.side_effect = reconcile_page
    monkeypatch.setattr("scrapeyard.storage.cleanup.time.monotonic", lambda: clock[0])

    with pytest.raises(CleanupIncompleteError) as exc_info:
        await run_cleanup(
            result_store,
            _config(
                result_cleanup_batch_size=2,
                cycle_max_items_per_phase=10,
                cycle_max_seconds=1.0,
            ),
        )

    assert exc_info.value.phases == ("artifact_reconciliation",)


@pytest.mark.asyncio
async def test_run_cleanup_removes_idempotency_and_scrubs_webhooks_with_bounds():
    result_store = _result_store_mock()
    job_store = AsyncMock()
    job_store.delete_expired_idempotency_records.return_value = 2
    outbox = AsyncMock()
    outbox.scrub_terminal_deliveries.return_value = WebhookRetentionSummary(2, 3)
    now = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)

    await run_cleanup(
        result_store,
        _config(
            idempotency_cleanup_batch_size=25,
            webhook_delivered_retention_days=7,
            webhook_failed_retention_days=30,
            webhook_cleanup_batch_size=25,
        ),
        webhook_outbox_store=outbox,
        job_store=job_store,
        now=now,
    )

    job_store.delete_expired_idempotency_records.assert_awaited_once_with(now, limit=25)
    outbox.scrub_terminal_deliveries.assert_awaited_once_with(
        delivered_before=now - timedelta(days=7),
        failed_before=now - timedelta(days=30),
        scrubbed_at=now,
        limit=25,
    )


@pytest.mark.asyncio
async def test_adhoc_history_cleanup_drains_error_batches_without_deleting_results():
    result_store, job_store, error_store = _history_cleanup_mocks()
    job_store.list_adhoc_jobs_for_retention.return_value = ["old-job"]
    job_store.reserve_job_deletion.side_effect = [
        DeletionReservationOutcome(
            DeletionReservationAction.created, "old-job", "run", JobStatus.complete, False
        ),
        DeletionReservationOutcome(
            DeletionReservationAction.resumed, "old-job", "run", JobStatus.deleting, False
        ),
    ]
    error_store.delete_errors_for_job_batch.side_effect = [(25, True), (2, False)]
    job_store.finalize_job_deletion.return_value = DeletionFinalizationOutcome(
        DeletionFinalizationAction.deleted, "old-job"
    )
    now = datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc)

    await run_cleanup(
        result_store,
        _config(history_policy=_history_policy()),
        job_store=job_store,
        error_store=error_store,
        now=now,
    )
    job_store.finalize_job_deletion.assert_awaited_once_with(
        "old-job",
        delete_results=False,
        preserve_idempotency_after=now,
    )
    assert job_store.reserve_job_deletion.await_count == 2
    assert error_store.delete_errors_for_job_batch.await_count == 2
    result_store.delete_results.assert_not_awaited()


@pytest.mark.asyncio
async def test_adhoc_history_finalization_failure_retries_persisted_reservation():
    result_store, job_store, error_store = _history_cleanup_mocks()
    job_store.list_adhoc_jobs_for_retention.return_value = ["old-job"]
    job_store.reserve_job_deletion.side_effect = [
        DeletionReservationOutcome(
            DeletionReservationAction.created, "old-job", "run", JobStatus.complete, False
        ),
        DeletionReservationOutcome(
            DeletionReservationAction.resumed, "old-job", "run", JobStatus.deleting, False
        ),
    ]
    error_store.delete_errors_for_job_batch.return_value = (0, False)
    job_store.finalize_job_deletion.side_effect = [
        RuntimeError("database unavailable"),
        DeletionFinalizationOutcome(DeletionFinalizationAction.deleted, "old-job"),
    ]
    cfg = _config(history_policy=_history_policy())

    with pytest.raises(CleanupIncompleteError, match="adhoc_finalization"):
        await run_cleanup(result_store, cfg, job_store=job_store, error_store=error_store)

    await run_cleanup(result_store, cfg, job_store=job_store, error_store=error_store)
    assert job_store.finalize_job_deletion.await_count == 2


@pytest.mark.asyncio
async def test_scheduled_history_error_failure_prevents_prune_until_retry():
    result_store, job_store, error_store = _history_cleanup_mocks()
    job_store.list_scheduled_runs_for_retention.return_value = [("job", "run")]
    error_store.delete_errors_for_run_batch.side_effect = [
        RuntimeError("errors database unavailable"),
        (0, False),
    ]
    job_store.prune_scheduled_run_for_retention.return_value = HistoryPruneResult(True, 1)
    cfg = _config(history_policy=_history_policy())

    with pytest.raises(CleanupIncompleteError, match="scheduled_errors"):
        await run_cleanup(result_store, cfg, job_store=job_store, error_store=error_store)
    job_store.prune_scheduled_run_for_retention.assert_not_awaited()

    await run_cleanup(result_store, cfg, job_store=job_store, error_store=error_store)
    job_store.prune_scheduled_run_for_retention.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing_target", "failing_method", "expected_phase", "expect_webhook_called"),
    [
        ("result_store", "delete_expired", "expired_result_retention", True),
        ("result_store", "prune_excess_per_job", "per_job_result_retention", True),
        ("result_store", "reconcile_artifacts", "artifact_reconciliation", True),
        ("outbox", "scrub_terminal_deliveries", "webhook_retention", True),
    ],
)
async def test_phase_failure_is_contained_without_leaking_error_text(
    caplog, failing_target, failing_method, expected_phase, expect_webhook_called
):
    result_store = _result_store_mock()
    job_store = AsyncMock()
    job_store.delete_expired_idempotency_records.return_value = 0
    outbox = AsyncMock()
    outbox.scrub_terminal_deliveries.return_value = WebhookRetentionSummary(0, 0)
    target = result_store if failing_target == "result_store" else outbox
    getattr(target, failing_method).side_effect = RuntimeError("secret text")

    with pytest.raises(CleanupIncompleteError, match=expected_phase):
        await run_cleanup(
            result_store,
            _config(
                webhook_delivered_retention_days=7,
                webhook_failed_retention_days=30,
                reconciliation_dry_run=False,
            ),
            webhook_outbox_store=outbox,
            job_store=job_store,
        )

    assert "error_type=RuntimeError" in caplog.text
    assert "secret text" not in caplog.text
    if expect_webhook_called:
        outbox.scrub_terminal_deliveries.assert_awaited_once()
    if failing_method == "delete_expired":
        result_store.prune_excess_per_job.assert_awaited_once_with(100, limit=500)
        result_store.reconcile_artifacts.assert_awaited_once()
        job_store.delete_expired_idempotency_records.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconciliation_operation_failures_mark_cleanup_incomplete(caplog):
    result_store = _result_store_mock()
    result_store.reconcile_artifacts.return_value = ResultReconciliationReport(
        dry_run=False,
        operation_failures=(
            ReconciliationOperationFailure(
                action="remove_run",
                identifier="project/job/run",
                error_type="OSError",
            ),
        ),
    )
    outbox = AsyncMock()
    outbox.scrub_terminal_deliveries.return_value = WebhookRetentionSummary(0, 0)

    with pytest.raises(CleanupIncompleteError, match="artifact_reconciliation"):
        await run_cleanup(
            result_store,
            _config(
                webhook_delivered_retention_days=7,
                webhook_failed_retention_days=30,
                reconciliation_dry_run=False,
            ),
            webhook_outbox_store=outbox,
        )

    outbox.scrub_terminal_deliveries.assert_awaited_once()
    assert "completed with operation failures" in caplog.text


@pytest.mark.asyncio
async def test_artifact_findings_metrics_increment_only_on_failures(caplog):
    def _snapshot() -> dict[str, float]:
        return {
            kind.value: CLEANUP_ARTIFACT_FINDINGS.labels(kind.value)._value.get()
            for kind in ResultArtifactFailureKind
        }

    clean_store = _result_store_mock()
    clean_store.reconcile_artifacts.return_value = ResultReconciliationReport(
        dry_run=True, valid_artifacts=3
    )
    before = _snapshot()
    await run_cleanup(clean_store, _config())
    assert _snapshot() == before
    assert "retained-result integrity failures" not in caplog.text

    dirty_store = _result_store_mock()
    dirty_store.reconcile_artifacts.return_value = ResultReconciliationReport(
        dry_run=True,
        missing_result_files=1,
        corrupt_result_files=1,
        unreadable_result_files=1,
        unsafe_metadata_paths=1,
        artifact_failures=tuple(
            ResultArtifactFailure(job_id="job", run_id=f"run-{kind.value}", kind=kind)
            for kind in ResultArtifactFailureKind
        ),
    )
    await run_cleanup(dirty_store, _config())
    assert _snapshot() == {kind: value + 1 for kind, value in before.items()}
    assert "retained-result integrity failures" in caplog.text
    assert "job" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["delete_expired", "prune_excess_per_job", "reconcile_artifacts"])
async def test_cleanup_cancellation_propagates(phase):
    result_store = _result_store_mock()
    getattr(result_store, phase).side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_cleanup(result_store, _config())


# --- Background Cleanup Loop ---


@pytest.mark.asyncio
async def test_cleanup_loop_promptly_reschedules_saturated_cycle(monkeypatch):
    delays: list[float] = []
    settings = ServiceSettings(
        storage_cleanup_cycle_max_items_per_phase=100,
        storage_cleanup_catchup_delay_seconds=2.5,
    )

    async def fake_run_cleanup(**_kwargs):
        return CleanupCycleOutcome(saturated=True, processed_items=100)

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr("scrapeyard.storage.cleanup.get_settings", lambda: settings)
    monkeypatch.setattr("scrapeyard.storage.cleanup.run_cleanup", fake_run_cleanup)
    monkeypatch.setattr("scrapeyard.storage.cleanup.asyncio.sleep", fake_sleep)

    task = start_cleanup_loop(MagicMock(), interval_hours=6)
    with pytest.raises(asyncio.CancelledError):
        await task

    assert delays == [2.5]


@pytest.mark.asyncio
async def test_cleanup_loop_reloads_service_settings_and_wires_all_retention_policies(monkeypatch):
    calls: list[dict] = []
    settings_iter = iter(
        [
            ServiceSettings(
                storage_retention_days=7,
                storage_max_results_per_job=20,
                storage_cleanup_batch_size=50,
                storage_orphan_grace_seconds=3600,
                storage_reconciliation_dry_run=True,
                webhook_delivered_retention_days=2,
                webhook_failed_retention_days=14,
                webhook_dispatch_batch_size=25,
                idempotency_cleanup_batch_size=30,
                history_adhoc_job_retention_days=31,
                history_scheduled_run_retention_days=32,
                history_scheduled_run_retention_count=33,
                history_error_retention_days=34,
                history_webhook_tombstone_retention_days=35,
                history_adhoc_job_cleanup_batch_size=36,
                history_scheduled_run_cleanup_batch_size=37,
                history_error_cleanup_batch_size=38,
            ),
            ServiceSettings(
                storage_retention_days=14,
                storage_max_results_per_job=40,
                storage_cleanup_batch_size=75,
                storage_orphan_grace_seconds=7200,
                storage_reconciliation_dry_run=False,
            ),
        ]
    )

    async def fake_run_cleanup(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("scrapeyard.storage.cleanup.get_settings", lambda: next(settings_iter))
    monkeypatch.setattr("scrapeyard.storage.cleanup.run_cleanup", fake_run_cleanup)
    outbox, job_store, error_store = MagicMock(), MagicMock(), MagicMock()

    task = start_cleanup_loop(
        MagicMock(),
        outbox,
        interval_hours=0,
        job_store=job_store,
        error_store=error_store,
    )
    with pytest.raises(asyncio.CancelledError):
        await task

    first, second = calls[0]["config"], calls[1]["config"]
    assert [first.retention_days, second.retention_days] == [7, 14]
    assert [first.max_results_per_job, second.max_results_per_job] == [20, 40]
    assert [first.result_cleanup_batch_size, second.result_cleanup_batch_size] == [50, 75]
    assert [first.orphan_grace_seconds, second.orphan_grace_seconds] == [3600, 7200]
    assert [first.reconciliation_dry_run, second.reconciliation_dry_run] == [True, False]
    assert calls[0]["webhook_outbox_store"] is outbox
    assert calls[0]["job_store"] is job_store and calls[0]["error_store"] is error_store
    assert (first.webhook_delivered_retention_days, first.webhook_failed_retention_days) == (2, 14)
    assert first.webhook_cleanup_batch_size == 25
    assert first.idempotency_cleanup_batch_size == 30
    assert first.history_policy == HistoryRetentionPolicy(
        adhoc_job_retention_days=31,
        scheduled_run_retention_days=32,
        scheduled_run_retention_count=33,
        error_retention_days=34,
        webhook_tombstone_retention_days=35,
        adhoc_job_batch_size=36,
        scheduled_run_batch_size=37,
        error_batch_size=38,
    )


@pytest.mark.asyncio
async def test_cleanup_monitor_allows_one_failure_then_records_recovery(monkeypatch) -> None:
    clock = [0.0]
    monitor = BackgroundLoopMonitor("cleanup", interval_seconds=1, clock=lambda: clock[0])
    recovered = asyncio.Event()
    calls = 0

    async def fake_run_cleanup(**_kwargs):
        nonlocal calls
        calls += 1
        clock[0] += 1
        if calls == 1:
            raise RuntimeError("transient")
        if calls == 2:
            recovered.set()
            return
        raise asyncio.CancelledError

    monkeypatch.setattr("scrapeyard.storage.cleanup.run_cleanup", fake_run_cleanup)
    task = start_cleanup_loop(MagicMock(), interval_hours=0, monitor=monitor)
    with pytest.raises(asyncio.CancelledError):
        await task

    assert recovered.is_set()
    assert monitor.consecutive_failures == 0


@pytest.mark.asyncio
async def test_cleanup_monitor_exposes_repeated_incomplete_passes(monkeypatch) -> None:
    clock = [0.0]
    monitor = BackgroundLoopMonitor("cleanup", interval_seconds=1, clock=lambda: clock[0])
    failed_twice = asyncio.Event()
    calls = 0

    async def fake_run_cleanup(**_kwargs):
        nonlocal calls
        calls += 1
        clock[0] += 1
        if calls == 2:
            failed_twice.set()
        raise RuntimeError("cleanup phases failed")

    monkeypatch.setattr("scrapeyard.storage.cleanup.run_cleanup", fake_run_cleanup)
    task = start_cleanup_loop(MagicMock(), interval_hours=0, monitor=monitor)
    try:
        await asyncio.wait_for(failed_twice.wait(), timeout=1)
        await asyncio.sleep(0)
        probe = probe_background_service("cleanup", monitor)
        assert probe.ok is False
        assert "consecutive_failures=" in (probe.detail or "")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cleanup_monitor_reports_stopped_task(monkeypatch) -> None:
    monitor = BackgroundLoopMonitor("cleanup", interval_seconds=1)

    async def stop_after_pass(**_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr("scrapeyard.storage.cleanup.run_cleanup", stop_after_pass)
    task = start_cleanup_loop(MagicMock(), interval_hours=0, monitor=monitor)
    await asyncio.gather(task, return_exceptions=True)

    probe = probe_background_service("cleanup", monitor)
    assert probe.ok is False
    assert probe.detail == "cleanup task stopped"
