"""Test fail_strategy behavior in scrape_task."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from scrapeyard.config.schema import FailStrategy, OnEmptyAction, WebhookConfig, WebhookStatus
from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import ErrorType, JobStatus
from scrapeyard.storage.types import SaveResultMeta
from tests.unit.worker_helpers import make_config_mock, make_target, run_scrape_task


@pytest.mark.parametrize("denial", [ErrorType.blocked_response, ErrorType.challenge_page])
@pytest.mark.parametrize("outcome", ["failure", "warn", "retry"])
async def test_access_denial_stops_remaining_host_targets_in_partial_job(denial, outcome):
    """Kenzie capture: one 403 must not cause a second request to the source."""
    first = "https://www.example.com:8443/first"
    skipped = "https://example.com/second"
    independent = "https://other.example/third"
    config = make_config_mock(
        targets=[make_target(url) for url in (first, skipped, independent)],
        validation_overrides={
            "min_results": 1,
            "on_empty": OnEmptyAction(outcome if outcome != "failure" else "warn"),
        },
    )
    fetched: list[str] = []

    async def scrape(target, *_args, **_kwargs):
        fetched.append(target.url)
        if target.url == first:
            if outcome != "failure":
                return TargetResult(
                    url=first, status="success", data=[], debug={"classification": denial.value}
                )
            return TargetResult(
                url=first,
                status="failed",
                error_type=denial,
                http_status=403 if denial == ErrorType.blocked_response else 200,
                errors=["retained access-denial pattern"],
            )
        return TargetResult(url=target.url, status="success", data=[{"title": "Independent"}])

    outcome_res = await run_scrape_task(config, scrape, rate_limiter=LocalDomainRateLimiter())

    assert fetched == [first, independent]
    assert outcome_res.final_status == JobStatus.partial


@pytest.mark.parametrize(
    ("strategy", "results", "expected_status", "expected_a_data"),
    [
        (
            FailStrategy.partial,
            [
                TargetResult(url="http://a.com", status="success", data=[{"title": "A"}]),
                TargetResult(url="http://b.com", status="failed", errors=["timeout"]),
            ],
            JobStatus.partial,
            [{"title": "A"}],
        ),
        (
            FailStrategy.partial,
            [TargetResult(url="http://a.com", status="failed", errors=["timeout"])],
            JobStatus.failed,
            None,
        ),
        (
            FailStrategy.continue_,
            [
                TargetResult(url="http://a.com", status="success", data=[{"title": "A"}]),
                TargetResult(url="http://b.com", status="failed", errors=["timeout"]),
            ],
            JobStatus.complete,
            [{"title": "A"}],
        ),
        (
            FailStrategy.continue_,
            [TargetResult(url="http://a.com", status="failed", errors=["timeout"])],
            JobStatus.failed,
            None,
        ),
    ],
)
async def test_fail_strategy_status_and_saved_results(
    strategy, results, expected_status, expected_a_data
):
    cfg = make_config_mock(
        targets=[make_target(result.url) for result in results],
        fail_strategy=strategy,
    )
    outcome = await run_scrape_task(cfg, results, rate_limiter=LocalDomainRateLimiter())

    assert outcome.final_status == expected_status
    outcome.result_store.save_result.assert_called_once()
    assert outcome.result_store.save_result.call_args.kwargs["status"] == expected_status.value
    if expected_a_data is not None:
        assert outcome.saved_artifact["results"]["a.com"]["data"] == expected_a_data


@pytest.mark.parametrize(("group_by", "empty_results"), [("target", {}), ("merge", [])])
async def test_all_or_nothing_fails_atomically_in_both_grouping_modes(group_by, empty_results):
    """all_or_nothing: any failure yields JobStatus.failed and withholds partial data."""
    results = [
        TargetResult(url="http://a.com", status="success", data=[{"title": "A"}]),
        TargetResult(url="http://b.com", status="failed", errors=["timeout"]),
    ]
    cfg = make_config_mock(
        targets=[make_target(r.url) for r in results],
        fail_strategy=FailStrategy.all_or_nothing,
        group_by=group_by,
        webhook=WebhookConfig(url="https://hooks.example.com/callback", on=[WebhookStatus.failed]),
    )
    outcome = await run_scrape_task(cfg, results, rate_limiter=LocalDomainRateLimiter())

    assert outcome.final_status == JobStatus.failed
    assert results[0].data == [{"title": "A"}]
    call = outcome.result_store.save_result.call_args
    assert call.kwargs["record_count"] == 0
    assert call.kwargs["status"] == "failed"
    assert outcome.saved_artifact["results"] == empty_results
    successful_target = next(
        t for t in outcome.saved_artifact["targets"] if t["url"] == "http://a.com"
    )
    assert successful_target["count"] == 0
    assert successful_target["observed_count"] == 1
    finalization = outcome.job_store.finalize_owned_run.await_args
    assert finalization.args[3] == 0
    assert finalization.kwargs["webhook_delivery"].payload["result_count"] == 0


@pytest.mark.parametrize("group_by", ["target", "merge"])
async def test_fully_successful_all_or_nothing_publishes_all_records(group_by):
    cfg = make_config_mock(
        targets=[make_target("http://a.com")],
        fail_strategy=FailStrategy.all_or_nothing,
        group_by=group_by,
        webhook=WebhookConfig(url="https://hooks.example.com/callback"),
    )
    result_store = AsyncMock()
    result_store.save_result.return_value = SaveResultMeta(
        run_id="run-1", file_path="/tmp/results/run-1", record_count=1, serialized_bytes=256
    )
    results = [TargetResult(url="http://a.com", status="success", data=[{"title": "A"}])]
    outcome = await run_scrape_task(
        cfg, results, result_store=result_store, rate_limiter=LocalDomainRateLimiter()
    )

    assert outcome.final_status == JobStatus.complete
    if group_by == "target":
        assert outcome.saved_artifact["results"]["a.com"]["data"] == [{"title": "A"}]
    else:
        assert outcome.saved_artifact["results"] == [{"title": "A", "_source": "a.com"}]
    assert outcome.result_store.save_result.await_args.kwargs["record_count"] == 1
    assert outcome.job_store.finalize_owned_run.await_args.args[3] == 1
    assert (
        outcome.job_store.finalize_owned_run.await_args.kwargs["webhook_delivery"].payload[
            "result_count"
        ]
        == 1
    )


async def test_worker_passes_record_count_to_save_result():
    """Worker must pass len(flat_data) as record_count to save_result."""
    cfg = make_config_mock(targets=[make_target("http://a.com")])
    results = [
        TargetResult(url="http://a.com", status="success", data=[{"title": "A"}, {"title": "B"}])
    ]
    outcome = await run_scrape_task(cfg, results, rate_limiter=LocalDomainRateLimiter())

    outcome.result_store.save_result.assert_called_once()
    assert outcome.result_store.save_result.call_args.kwargs["record_count"] == 2
