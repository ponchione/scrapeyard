"""Tests for validation.on_empty behavior in scrape_task."""

from __future__ import annotations

import pytest

from scrapeyard.config.schema import OnEmptyAction
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import ActionTaken, JobStatus
from tests.unit.worker_helpers import make_config_mock, make_target, run_scrape_task

_INVALID = TargetResult(url="http://a.com", status="success", data=[{"title": ""}])
_VALID_A = TargetResult(url="http://a.com", status="success", data=[{"title": "ok"}])
_VALID_B = TargetResult(url="http://b.com", status="success", data=[{"title": "ok"}])


@pytest.mark.parametrize(
    (
        "on_empty",
        "urls",
        "results",
        "expected_status",
        "expected_count",
        "expected_action",
        "expected_resolved",
    ),
    [
        (OnEmptyAction.warn, ["http://a.com"], [_INVALID], JobStatus.complete, 1, ActionTaken.warn, False),
        (
            OnEmptyAction.skip,
            ["http://a.com", "http://b.com"],
            [_INVALID, _VALID_B],
            JobStatus.complete,
            1,
            ActionTaken.skip,
            False,
        ),
        (OnEmptyAction.fail, ["http://a.com"], [_INVALID], JobStatus.failed, 0, ActionTaken.fail, False),
        (
            OnEmptyAction.retry,
            ["http://a.com"],
            [_INVALID, _VALID_A],
            JobStatus.complete,
            1,
            ActionTaken.retry,
            True,
        ),
    ],
    ids=["warn", "skip", "fail", "retry"],
)
async def test_validation_on_empty_actions(
    on_empty, urls, results, expected_status, expected_count, expected_action, expected_resolved
):
    calls = 0
    iterator = iter(results)

    async def scrape(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return next(iterator)

    cfg = make_config_mock(
        targets=[make_target(url) for url in urls],
        validation_overrides={"required_fields": ["title"], "min_results": 1, "on_empty": on_empty},
    )
    outcome = await run_scrape_task(cfg, scrape)

    assert outcome.final_status == expected_status
    assert calls == len(results)
    save_call = outcome.result_store.save_result.call_args
    assert save_call.kwargs["record_count"] == expected_count
    assert save_call.kwargs["status"] == expected_status.value
    error = outcome.error_store.log_errors.call_args[0][0][0]
    assert error.action_taken == expected_action
    assert error.resolved is expected_resolved


async def test_required_price_keeps_map_listing_after_validation():
    map_priced = TargetResult(
        url="http://a.com",
        status="success",
        data=[{"title": "ok", "price": None, "pricing_visibility": "map"}],
    )
    cfg = make_config_mock(
        targets=[make_target("http://a.com")],
        validation_overrides={"required_fields": ["price"], "min_results": 1, "on_empty": OnEmptyAction.skip},
    )
    outcome = await run_scrape_task(cfg, [map_priced])

    assert outcome.final_status == JobStatus.complete
    assert outcome.result_store.save_result.call_args.kwargs["record_count"] == 1
    outcome.error_store.log_errors.assert_not_called()


async def test_worker_scopes_adaptive_state_by_project():
    seen_adaptive_dirs: list[str] = []

    async def scrape(*_args, **kwargs):
        seen_adaptive_dirs.append(kwargs["adaptive_dir"])
        return _VALID_A

    cfg = make_config_mock(
        targets=[make_target("http://a.com")],
        validation_overrides={"required_fields": ["title"], "min_results": 1, "on_empty": OnEmptyAction.warn},
    )
    await run_scrape_task(cfg, scrape)

    assert seen_adaptive_dirs == ["/tmp/adaptive/test"]
