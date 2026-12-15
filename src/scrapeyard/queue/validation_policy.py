"""Validation policy helpers for worker target results."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from scrapeyard.common.budgets import RunBudget
from scrapeyard.common.paths import safe_path_part
from scrapeyard.common.run_threads import run_thread_work
from scrapeyard.config.schema import OnEmptyAction, ScrapeConfig, TargetConfig
from scrapeyard.engine.fetch_classifier import ACCESS_DENIAL_TYPES
from scrapeyard.engine.rate_limiter import DomainRateLimiter
from scrapeyard.engine.resilience import ResultValidator, ValidationResult
from scrapeyard.engine.scrape_models import SELF_IMPOSED_ERROR_TYPES
from scrapeyard.engine.scraper import TargetResult, TargetStatus
from scrapeyard.engine.url_guard import redact_userinfo_in_url
from scrapeyard.models.job import ActionTaken, ErrorRecord, ErrorType
from scrapeyard.queue.cancellation import (
    CancellationCheckpoint,
    cancellation_checkpoint,
)
from scrapeyard.queue.error_records import (
    TargetErrorRecorder,
    validation_error_type,
)

logger = logging.getLogger(__name__)

ScrapeCallable = Callable[..., Awaitable[TargetResult]]


async def _validate_result(
    validator: ResultValidator,
    data: list[dict[str, object]],
    budget: RunBudget | None,
) -> ValidationResult:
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
    scrape: ScrapeCallable,
    proxy_url: str | None = None,
    target_index: int = 0,
    attempt: int = 1,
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

    # A challenge is an access decision, not an empty selector to retry.
    if validation_error_type(result) in ACCESS_DENIAL_TYPES:
        _record_validation_failure(
            recorder=recorder, target_cfg=target_cfg, attempt=attempt,
            result=result, action=ActionTaken.fail, message=validation.message,
        )
        return _build_validation_failed_result(target_cfg, result, validation.message)

    retry_error = _record_validation_failure(
        recorder=recorder,
        target_cfg=target_cfg,
        attempt=attempt,
        result=result,
        action=ActionTaken(validation.action.value),
        message=validation.message,
    )

    if validation.action == OnEmptyAction.warn:
        return _handle_warn_action(result, target_cfg, validation.message)
    if validation.action == OnEmptyAction.skip:
        return _handle_skip_action(result, target_cfg, validation.message)
    if validation.action == OnEmptyAction.fail:
        return _handle_fail_action(result, target_cfg, validation.message)

    logger.info(
        "Retrying target %s after validation failure: %s",
        redact_userinfo_in_url(target_cfg.url),
        validation.message,
    )
    await cancellation_checkpoint(
        cancellation_guard,
        "before_validation_retry",
    )
    return await _retry_after_validation_failure(
        target_cfg=target_cfg,
        domain=domain,
        adaptive=adaptive,
        config=config,
        adaptive_dir=adaptive_dir,
        run_artifacts_dir=run_artifacts_dir,
        recorder=recorder,
        rate_limiter=rate_limiter,
        validator=validator,
        scrape=scrape,
        proxy_url=proxy_url,
        target_index=target_index,
        budget=budget,
        cancellation_guard=cancellation_guard,
        retry_error=retry_error,
        replay=replay,
    )


def _record_validation_failure(
    *,
    recorder: TargetErrorRecorder,
    target_cfg: TargetConfig,
    attempt: int,
    result: TargetResult,
    action: ActionTaken,
    message: str,
) -> ErrorRecord:
    return recorder.record_validation_failure(
        target_url=target_cfg.url,
        fetcher_used=target_cfg.fetcher.value,
        attempt=attempt,
        result=result,
        action=action,
        message=message,
    )


def _handle_warn_action(result: TargetResult, target_cfg: TargetConfig, message: str) -> TargetResult:
    logger.warning("Validation warning for %s: %s", redact_userinfo_in_url(target_cfg.url), message)
    result.errors.append(message)
    return result


def _handle_skip_action(result: TargetResult, target_cfg: TargetConfig, message: str) -> TargetResult:
    logger.info("Skipping invalid result for %s: %s", redact_userinfo_in_url(target_cfg.url), message)
    return TargetResult(
        url=target_cfg.url,
        status=TargetStatus.success,
        data=[],
        errors=[*result.errors, message],
        pages_scraped=result.pages_scraped,
        debug=result.debug,
        pagination_stop_reason=result.pagination_stop_reason,
        recorded_at=result.recorded_at,
    )


def _handle_fail_action(result: TargetResult, target_cfg: TargetConfig, message: str) -> TargetResult:
    logger.info("Failing target %s due to validation: %s", redact_userinfo_in_url(target_cfg.url), message)
    return _build_validation_failed_result(target_cfg, result, message)


async def _retry_after_validation_failure(
    *,
    target_cfg: TargetConfig,
    domain: str,
    adaptive: bool,
    config: ScrapeConfig,
    adaptive_dir: str,
    run_artifacts_dir: str | None,
    recorder: TargetErrorRecorder,
    rate_limiter: DomainRateLimiter,
    validator: ResultValidator,
    scrape: ScrapeCallable,
    proxy_url: str | None,
    target_index: int,
    budget: RunBudget | None,
    cancellation_guard: CancellationCheckpoint | None,
    retry_error: ErrorRecord,
    replay: bool,
) -> TargetResult:
    retry_result = await scrape(
        target_cfg,
        adaptive,
        config.retry,
        adaptive_dir=adaptive_dir,
        proxy_url=proxy_url,
        artifacts_dir=_build_retry_artifacts_dir(
            run_artifacts_dir,
            domain,
            target_index,
        ),
        budget=budget,
        cancellation_guard=cancellation_guard,
        rate_limiter=rate_limiter,
        domain_rate_limit=config.execution.domain_rate_limit,
    )
    await cancellation_checkpoint(
        cancellation_guard,
        "after_validation_retry",
    )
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

    _record_validation_failure(
        recorder=recorder,
        target_cfg=target_cfg,
        attempt=2,
        result=retry_result,
        action=ActionTaken.fail,
        message=retry_validation.message,
    )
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


def _build_retry_artifacts_dir(
    run_artifacts_dir: str | None,
    domain: str,
    target_index: int,
) -> str | None:
    return (
        None
        if run_artifacts_dir is None
        else str(
            Path(run_artifacts_dir)
            / safe_path_part(domain, label="target domain")
            / f"target-{target_index + 1:04d}"
            / "attempt-2"
        )
    )
