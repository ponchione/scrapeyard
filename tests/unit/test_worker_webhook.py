"""Tests for webhook dispatch wiring in scrape_task."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from scrapeyard.config.schema import WebhookConfig, WebhookStatus
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import JobStatus
from tests.unit.worker_helpers import make_config_mock, make_job, run_scrape_task

_OK = TargetResult(url="http://a.com", status="success", data=[{"title": "A"}])
_FAIL = TargetResult(url="http://a.com", status="failed", data=[], errors=["boom"])


@pytest.mark.parametrize(
    ("webhook_config", "with_dispatcher", "target_result", "expected_event"),
    [
        (WebhookConfig(url="https://hooks.example.com/callback"), True, _OK, "job.complete"),
        (None, True, _OK, None),
        (WebhookConfig(url="https://hooks.example.com/callback"), False, _OK, "job.complete"),
        (
            WebhookConfig(url="https://hooks.example.com/callback", on=[WebhookStatus.failed]),
            True,
            _OK,
            None,
        ),
        (
            WebhookConfig(url="https://hooks.example.com/callback", on=[WebhookStatus.failed]),
            True,
            _FAIL,
            "job.failed",
        ),
    ],
    ids=["complete", "unconfigured", "no-dispatcher", "filtered-out", "failed"],
)
async def test_webhook_intent_and_notify_matrix(
    webhook_config, with_dispatcher, target_result, expected_event
):
    dispatcher = AsyncMock() if with_dispatcher else None
    result_store = AsyncMock()
    result_store.save_result.return_value = MagicMock(
        run_id="run-1",
        file_path="/tmp/results/fail" if target_result is _FAIL else "/tmp/results/run-1",
        record_count=0 if target_result is _FAIL else 1,
    )

    outcome = await run_scrape_task(
        make_config_mock(webhook=webhook_config),
        [target_result],
        result_store=result_store,
        webhook_dispatcher=dispatcher,
    )

    finalization = outcome.job_store.finalize_owned_run.await_args
    durable = finalization.kwargs["webhook_delivery"]
    if expected_event is None:
        assert durable is None
        assert dispatcher is not None
        dispatcher.notify.assert_not_called()
        return

    assert durable is not None
    assert durable.event == expected_event
    assert durable.delivery_id == durable.payload["delivery_id"]
    assert durable.payload["job_id"] == "job-1"
    assert durable.payload["run_id"] == finalization.args[1]
    if target_result is _FAIL:
        assert durable.payload["result_path"] == "/tmp/results/fail"
        assert durable.payload["result_count"] == 0
    if dispatcher is not None:
        dispatcher.notify.assert_awaited_once_with()


async def test_webhook_notify_failure_does_not_fail_successful_job():
    dispatcher = AsyncMock()
    dispatcher.notify.side_effect = RuntimeError("dispatcher wake failed")

    outcome = await run_scrape_task(
        make_config_mock(webhook=WebhookConfig(url="https://hooks.example.com/callback")),
        [_OK],
        webhook_dispatcher=dispatcher,
    )

    assert outcome.final_status == JobStatus.complete
    durable = outcome.job_store.finalize_owned_run.await_args.kwargs["webhook_delivery"]
    assert durable is not None
    assert durable.payload["delivery_id"] == durable.delivery_id


async def test_fault_after_result_save_uses_atomic_crash_intent():
    dispatcher = AsyncMock()
    job_store = AsyncMock()
    job_store.get_job.return_value = make_job(current_run_id="run-1")
    job_store.claim_run.return_value = True
    job_store.run_is_active.return_value = True
    job_store.finalize_owned_run.side_effect = RuntimeError("terminal transaction fault")
    error_store = AsyncMock()
    error_store.count_errors_for_run.return_value = 2

    outcome = await run_scrape_task(
        make_config_mock(
            webhook=WebhookConfig(
                url="https://hooks.example.com/callback",
                on=[WebhookStatus.complete, WebhookStatus.failed],
            )
        ),
        [_OK],
        job_store=job_store,
        error_store=error_store,
        webhook_dispatcher=dispatcher,
    )

    outcome.result_store.save_result.assert_awaited_once()
    outcome.result_store.delete_result.assert_awaited_once_with("job-1", "run-1")
    assert job_store.finalize_owned_run.await_args.kwargs["webhook_delivery"].event == "job.complete"
    failed_intent = job_store.fail_owned_run.await_args.kwargs["webhook_delivery"]
    assert failed_intent.event == "job.failed"
    assert failed_intent.payload["error_count"] == 2
    dispatcher.notify.assert_awaited_once_with()
