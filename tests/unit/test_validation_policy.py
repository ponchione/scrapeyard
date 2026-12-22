from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from scrapeyard.common.budgets import RunBudget
from scrapeyard.config.schema import OnEmptyAction
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import ActionTaken, ErrorType
from scrapeyard.queue.error_records import TargetErrorRecorder
from scrapeyard.queue.validation_policy import apply_validation
from tests.unit.worker_helpers import make_target


def _recorder(pending_errors, circuit_breaker=None) -> TargetErrorRecorder:
    return TargetErrorRecorder(
        job_id="job-1",
        run_id="run-1",
        project="test",
        pending_errors=pending_errors,
        circuit_breaker=circuit_breaker or MagicMock(),
    )


def _config(domain_rate_limit: int = 0) -> MagicMock:
    config = MagicMock(project="test", retry=MagicMock())
    config.execution.domain_rate_limit = domain_rate_limit
    return config


@pytest.mark.asyncio
async def test_apply_validation_warn_appends_warning_and_returns_original_result():
    target = make_target("https://example.com")
    result = TargetResult(url=target.url, status="success", data=[], errors=[])
    validator = MagicMock()
    validator.validate.return_value = MagicMock(
        passed=False,
        action=OnEmptyAction.warn,
        message="no rows found",
    )
    pending_errors = []
    rate_limiter = AsyncMock()

    validated = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=result,
        config=_config(),
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir="/tmp/artifacts",
        recorder=_recorder(pending_errors),
        rate_limiter=rate_limiter,
        validator=validator,
        scrape=AsyncMock(),
    )

    assert validated is result
    assert result.errors == ["no rows found"]
    rate_limiter.acquire.assert_not_awaited()
    assert len(pending_errors) == 1
    assert pending_errors[0].action_taken == ActionTaken.warn
    assert pending_errors[0].error_type == ErrorType.content_empty


@pytest.mark.asyncio
async def test_successful_validation_retry_resolves_the_initial_error():
    target = make_target("https://example.com")
    first = TargetResult(url=target.url, status="success", data=[])
    retried = TargetResult(url=target.url, status="success", data=[{"title": "ok"}])
    validator = MagicMock()
    validator.validate.side_effect = [
        MagicMock(passed=False, action=OnEmptyAction.retry, message="empty first pass"),
        MagicMock(passed=True),
    ]
    pending_errors = []
    rate_limiter = AsyncMock()

    async def scrape_at_request_boundary(*_args, **kwargs):
        await kwargs["rate_limiter"].acquire(
            "example.com",
            kwargs["domain_rate_limit"],
        )
        return retried

    validated = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=first,
        config=_config(domain_rate_limit=4),
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir=None,
        recorder=_recorder(pending_errors),
        rate_limiter=rate_limiter,
        validator=validator,
        scrape=scrape_at_request_boundary,
    )

    assert validated is retried
    assert len(pending_errors) == 1
    assert pending_errors[0].action_taken == ActionTaken.retry
    assert pending_errors[0].resolved is True
    rate_limiter.acquire.assert_awaited_once_with("example.com", 4)


@pytest.mark.asyncio
async def test_validation_retry_preserves_both_attempt_screenshots(tmp_path):
    target = make_target("https://example.com/products")
    first_dir = tmp_path / "artifacts" / "example.com" / "target-0005" / "attempt-1"
    first_dir.mkdir(parents=True)
    first_screenshot = first_dir / "dynamic-main.png"
    first_screenshot.write_bytes(b"first-attempt")
    first = TargetResult(
        url=target.url,
        status="success",
        data=[],
        debug={"screenshot_path": str(first_screenshot)},
    )
    validator = MagicMock()
    validator.validate.side_effect = [
        MagicMock(passed=False, action=OnEmptyAction.retry, message="empty"),
        MagicMock(passed=True),
    ]

    async def retry_scrape(*_args, **kwargs):
        retry_dir = Path(kwargs["artifacts_dir"])
        retry_dir.mkdir(parents=True)
        retry_screenshot = retry_dir / "dynamic-main.png"
        retry_screenshot.write_bytes(b"second-attempt")
        return TargetResult(
            url=target.url,
            status="success",
            data=[{"title": "ok"}],
            debug={"screenshot_path": str(retry_screenshot)},
        )

    retried = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=first,
        config=_config(),
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir=str(tmp_path / "artifacts"),
        recorder=_recorder([]),
        rate_limiter=AsyncMock(),
        validator=validator,
        scrape=retry_scrape,
        target_index=4,
    )

    retry_screenshot = Path(retried.debug["screenshot_path"])
    assert first_screenshot != retry_screenshot
    assert first_screenshot.read_bytes() == b"first-attempt"
    assert retry_screenshot.read_bytes() == b"second-attempt"
    assert retry_screenshot.parent.name == "attempt-2"


@pytest.mark.asyncio
async def test_apply_validation_retry_returns_failed_result_after_second_invalid_response():
    target = make_target("https://example.com")
    first = TargetResult(url=target.url, status="success", data=[], errors=[])
    retried = TargetResult(
        url=target.url,
        status="success",
        data=[],
        errors=[],
        debug={"classification": "selector_miss"},
    )
    validator = MagicMock()
    validator.validate.side_effect = [
        MagicMock(passed=False, action=OnEmptyAction.retry, message="empty first pass"),
        MagicMock(passed=False, action=OnEmptyAction.retry, message="still empty"),
    ]
    scrape = AsyncMock(return_value=retried)
    pending_errors = []
    circuit_breaker = MagicMock()
    rate_limiter = AsyncMock()

    validated = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=True,
        result=first,
        config=_config(domain_rate_limit=4),
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir="/tmp/artifacts",
        recorder=_recorder(pending_errors, circuit_breaker),
        rate_limiter=rate_limiter,
        validator=validator,
        scrape=scrape,
        proxy_url="http://proxy.internal:8080",
    )

    assert validated.status == "failed"
    assert validated.error_type == ErrorType.selector_miss
    assert validated.errors == ["still empty"]
    rate_limiter.acquire.assert_not_awaited()
    assert scrape.await_count == 1
    assert scrape.await_args.kwargs["rate_limiter"] is rate_limiter
    assert scrape.await_args.kwargs["domain_rate_limit"] == 4
    circuit_breaker.record_success.assert_called_once_with("example.com", None)
    assert [record.action_taken for record in pending_errors] == [
        ActionTaken.retry,
        ActionTaken.fail,
    ]
    assert all(record.resolved is False for record in pending_errors)


@pytest.mark.asyncio
async def test_failed_validation_retry_combines_multiple_errors_once():
    target = make_target("https://example.com")
    first = TargetResult(url=target.url, status="success", data=[])
    retried = TargetResult(
        url=target.url,
        status="failed",
        errors=["timeout", "proxy refused"],
    )
    validator = MagicMock()
    validator.validate.return_value = MagicMock(
        passed=False,
        action=OnEmptyAction.retry,
        message="empty first pass",
    )
    pending_errors = []

    validated = await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=first,
        config=_config(),
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir=None,
        recorder=_recorder(pending_errors),
        rate_limiter=AsyncMock(),
        validator=validator,
        scrape=AsyncMock(return_value=retried),
    )

    assert validated is retried
    assert [record.error_message for record in pending_errors] == [
        "empty first pass",
        "timeout; proxy refused",
    ]


@pytest.mark.asyncio
async def test_validation_retry_passes_budget_to_request_boundary():
    target = make_target("https://example.com")
    result = TargetResult(url=target.url, status="success", data=[])
    validator = MagicMock()
    validator.validate.return_value = MagicMock(
        passed=False,
        action=OnEmptyAction.retry,
        message="empty first pass",
    )
    rate_limiter = AsyncMock()

    # Validation runs on a run thread under this budget, so the duration must
    # outlast a slow CI runner; this test is not about the deadline.
    budget = RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=1000,
        max_extracted_records=100,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=1000,
    )
    scrape = AsyncMock(return_value=TargetResult(url=target.url, status="failed"))

    await apply_validation(
        target_cfg=target,
        domain="example.com",
        adaptive=False,
        result=result,
        config=_config(domain_rate_limit=5),
        adaptive_dir="/tmp/adaptive",
        run_artifacts_dir=None,
        recorder=_recorder([]),
        rate_limiter=rate_limiter,
        validator=validator,
        scrape=scrape,
        budget=budget,
    )

    rate_limiter.acquire.assert_not_awaited()
    assert scrape.await_args.kwargs["budget"] is budget
