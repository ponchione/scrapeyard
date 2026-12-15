"""Validation policy helpers for worker target results."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from scrapeyard.common.budgets import RunBudget
from scrapeyard.common.run_threads import run_thread_work
from scrapeyard.config.schema import OnEmptyAction, ScrapeConfig, TargetConfig
from scrapeyard.engine.fetch_classifier import ACCESS_DENIAL_TYPES
from scrapeyard.engine.rate_limiter import DomainRateLimiter
from scrapeyard.engine.resilience import ResultValidator, ValidationResult
from scrapeyard.engine.scrape_models import SELF_IMPOSED_ERROR_TYPES
from scrapeyard.engine.scraper import TargetResult, TargetStatus
from scrapeyard.engine.url_guard import redact_userinfo_in_url
from scrapeyard.models.job import ActionTaken, ErrorType
from scrapeyard.queue.cancellation import (
    CancellationCheckpoint,
    cancellation_checkpoint,
)
from scrapeyard.queue.error_records import (
    TargetErrorRecorder,
    validation_error_type,
)
from scrapeyard.queue.target_execution import build_attempt_artifacts_dir

logger = logging.getLogger(__name__)

_INLINE_VALIDATION_RECORD_THRESHOLD = 256


async def _validate_result(
    validator: ResultValidator,
    data: list[dict[str, object]],
    budget: RunBudget | None,
) -> ValidationResult:
    if len(data) < _INLINE_VALIDATION_RECORD_THRESHOLD or not getattr(
        validator, "_required_fields", None
    ):
        if budget is not None:
            budget.check_deadline()
        return validator.validate(data, budget=budget)
    return await run_thread_work(
        validator.validate,
        data,
        run_budget=budget,
        budget=budget,
    )


async def apply_validation(
    *,
    target_cfg: TargetConfig,
    domain: str,
    adaptive: bool,
    result: TargetResult,
    config: ScrapeConfig,
    adaptive_dir: str,
    run_artifacts_dir: str | None,
    recorder: TargetErrorRecorder,
    rate_limiter: DomainRateLimiter,
    validator: ResultValidator,
    scrape: Callable[..., Awaitable[TargetResult]],
    proxy_url: str | None = None,
    target_index: int = 0,
    budget: RunBudget | None = None,
    cancellation_guard: CancellationCheckpoint | None = None,
    replay: bool = False,
) -> TargetResult:
    """Validate a successful result; retry once on validation failure."""
    if not result.is_success:
        return result

    validation = await _validate_result(validator, result.data, budget)
    if validation.passed:
        return result

    def _record_failure(
        attempt: int,
        target_result: TargetResult,
        action: ActionTaken,
        message: str,
    ) -> object:
        return recorder.record_validation_failure(
            target_url=target_cfg.url,
            fetcher_used=target_cfg.fetcher.value,
            attempt=attempt,
            result=target_result,
            action=action,
            message=message,
        )

    # A challenge is an access decision, not an empty selector to retry.
    if validation_error_type(result) in ACCESS_DENIAL_TYPES:
        _record_failure(1, result, ActionTaken.fail, validation.message)
        return _build_validation_failed_result(target_cfg, result, validation.message)

    retry_error = recorder.record_validation_failure(
        target_url=target_cfg.url,
        fetcher_used=target_cfg.fetcher.value,
        attempt=1,
        result=result,
        action=ActionTaken(validation.action.value),
        message=validation.message,
    )

    safe_url = redact_userinfo_in_url(target_cfg.url)
    if validation.action == OnEmptyAction.warn:
        logger.warning("Validation warning for %s: %s", safe_url, validation.message)
        result.errors.append(validation.message)
        return result
    if validation.action == OnEmptyAction.skip:
        logger.info("Skipping invalid result for %s: %s", safe_url, validation.message)
        return TargetResult(
            url=target_cfg.url,
            status=TargetStatus.success,
            data=[],
            errors=[*result.errors, validation.message],
            pages_scraped=result.pages_scraped,
            debug=result.debug,
            pagination_stop_reason=result.pagination_stop_reason,
            recorded_at=result.recorded_at,
        )
    if validation.action == OnEmptyAction.fail:
        logger.info("Failing target %s due to validation: %s", safe_url, validation.message)
        return _build_validation_failed_result(target_cfg, result, validation.message)

    logger.info("Retrying target %s after validation failure: %s", safe_url, validation.message)
    await cancellation_checkpoint(cancellation_guard, "before_validation_retry")
    retry_result = await scrape(
        target_cfg,
        adaptive,
        config.retry,
        adaptive_dir=adaptive_dir,
        proxy_url=proxy_url,
        artifacts_dir=build_attempt_artifacts_dir(
            run_artifacts_dir,
            domain,
            target_index,
            attempt=2,
        ),
        budget=budget,
        cancellation_guard=cancellation_guard,
        rate_limiter=rate_limiter,
        domain_rate_limit=config.execution.domain_rate_limit,
    )
    await cancellation_checkpoint(cancellation_guard, "after_validation_retry")
    if not retry_result.is_success:
        if replay or retry_result.error_type in SELF_IMPOSED_ERROR_TYPES:
            recorder.record_uncounted_failure(
                target_url=target_cfg.url,
                fetcher_used=target_cfg.fetcher.value,
                result=retry_result,
                attempt=2,
            )
            return retry_result
        logger.info("Recording failure for domain %s after validation retry", domain)
        recorder.record_target_failure(
            domain=domain,
            target_url=target_cfg.url,
            attempt=2,
            fetcher_used=target_cfg.fetcher.value,
            action=ActionTaken.fail,
            result=retry_result,
            default_error_type=ErrorType.http_error,
            combine_errors=True,
        )
        return retry_result

    if not replay:
        recorder.record_success(domain)
    retry_validation = await _validate_result(validator, retry_result.data, budget)
    if retry_validation.passed:
        retry_error.resolved = True
        return retry_result

    _record_failure(2, retry_result, ActionTaken.fail, retry_validation.message)
    return _build_validation_failed_result(target_cfg, retry_result, retry_validation.message)


def _build_validation_failed_result(
    target_cfg: TargetConfig,
    result: TargetResult,
    message: str,
) -> TargetResult:
    return TargetResult(
        url=target_cfg.url,
        status=TargetStatus.failed,
        data=[],
        errors=[*result.errors, message],
        pages_scraped=result.pages_scraped,
        error_type=validation_error_type(result),
        error_detail=message,
        debug=result.debug,
        pagination_stop_reason=result.pagination_stop_reason,
        recorded_at=result.recorded_at,
    )
