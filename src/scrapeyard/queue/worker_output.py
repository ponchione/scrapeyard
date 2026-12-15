"""Result assembly, final status determination, and deployment-secret redaction."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from scrapeyard.common.budgets import RunBudget
from scrapeyard.common.json_encoding import compact_json_size
from scrapeyard.common.time import utc_now
from scrapeyard.config.schema import FailStrategy, GroupBy, PageCacheMode, ScrapeConfig
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.engine.url_guard import (
    redact_deployment_secret_values,
    redact_deployment_secrets,
    redact_deployment_secrets_with_count,
    redact_sensitive_mapping,
    redact_userinfo_in_text,
    redact_userinfo_in_url,
    url_host_label,
)
from scrapeyard.models.job import JobStatus
from scrapeyard.queue.worker_context import JobExecutionContext

_MERGE_RESERVE_CHUNK = 256


def annotate_run_output(
    output_data: dict[str, Any],
    context: JobExecutionContext,
) -> None:
    """Report cache mode and domain-guard outcomes alongside the run budget."""
    if context.domain_policy is not None and isinstance(output_data.get("run_budget"), dict):
        output_data["run_budget"]["domain_guard"] = context.domain_policy.snapshot()
    if context.config.execution.page_cache is not PageCacheMode.off:
        output_data["page_cache"] = context.config.execution.page_cache.value


def determine_final_status(
    config: ScrapeConfig,
    all_results: list[TargetResult],
) -> JobStatus:
    """Determine the final job status based on results and fail_strategy."""
    failed_count = sum(1 for result in all_results if result.is_failed)
    has_data = any(result.data for result in all_results)
    fail_strategy = config.execution.fail_strategy

    if fail_strategy == FailStrategy.all_or_nothing:
        return JobStatus.failed if failed_count > 0 else JobStatus.complete
    if fail_strategy == FailStrategy.continue_:
        return JobStatus.complete if has_data else JobStatus.failed
    if failed_count == len(all_results) or not has_data:
        return JobStatus.failed
    return JobStatus.partial if failed_count > 0 else JobStatus.complete


def _redact_text(text: str, secret_values: Any) -> str:
    if secret_values:
        text = redact_deployment_secrets(text, secret_values)
    return redact_userinfo_in_text(text)


def _redact_url(url: str, secret_values: Any) -> str:
    if secret_values:
        url = redact_deployment_secrets(url, secret_values)
    return redact_userinfo_in_url(url)


def _target_result_details(
    result: TargetResult,
    *,
    records_accepted: bool = True,
    secret_values: Any = None,
) -> dict[str, Any]:
    debug = (
        redact_sensitive_mapping(result.debug, secret_values=secret_values)
        if result.debug is not None
        else None
    )
    if isinstance(debug, dict):
        debug["screenshot_path"] = None
    return {
        "status": result.status_value,
        "count": len(result.data) if records_accepted else 0,
        "observed_count": len(result.data),
        "pagination": {
            "stop_reason": result.pagination_stop_reason,
            "exhausted": result.pagination_stop_reason == "exhausted",
        },
        **({"recorded_at": result.recorded_at} if result.recorded_at else {}),
        "debug": debug,
        "error_type": result.error_type.value if result.error_type else None,
        "error_detail": (
            _redact_text(result.error_detail, secret_values)
            if result.error_detail is not None
            else None
        ),
    }


def _unique_result_group_key(grouped: dict[str, Any], base_key: str) -> str:
    if base_key not in grouped:
        return base_key
    index = 2
    while f"{base_key}#{index}" in grouped:
        index += 1
    return f"{base_key}#{index}"


def format_output(
    config: ScrapeConfig,
    all_results: list[TargetResult],
    job_id: str,
    final_status: JobStatus,
    all_errors: list[str],
    *,
    publish_results: bool = True,
    record_redaction_count: int = 0,
    budget: RunBudget | None = None,
    now_fn: Callable[[], datetime] = utc_now,
    size_fn: Callable[[Any], int] = compact_json_size,
) -> dict[str, Any]:
    """Build and redact the output data dict for result storage."""
    secret_values = config.resolved_secret_values
    redaction_count = record_redaction_count

    redacted_errors: list[str] = []
    for error in all_errors:
        redacted_error = _redact_text(error, secret_values)
        if budget is not None:
            budget.reserve_estimated_result_bytes(size_fn(redacted_error) + 1)
        redacted_errors.append(redacted_error)

    target_details: list[dict[str, Any]] = []
    target_summaries: list[dict[str, Any]] = []
    for result in all_results:
        details = _target_result_details(
            result,
            records_accepted=publish_results,
            secret_values=secret_values,
        )
        target_details.append(details)
        target_summary = {
            "url": _redact_url(result.url, secret_values),
            **details,
            "pages_scraped": result.pages_scraped,
            "errors": [_redact_text(error, secret_values) for error in result.errors],
        }
        if budget is not None:
            budget.reserve_estimated_result_bytes(size_fn(target_summary) + 1)
        target_summaries.append(target_summary)

    job_meta_header: dict[str, Any] = redact_sensitive_mapping(
        {
            "project": config.project,
            "name": config.name,
            "job_id": job_id,
            "status": final_status.value,
            "completed_at": now_fn().isoformat(),
        },
        secret_values=secret_values,
    )
    output: dict[str, Any] = {
        **job_meta_header,
        "errors": redacted_errors,
        "targets": target_summaries,
    }
    if budget is not None:
        budget.reserve_estimated_result_bytes(
            size_fn({**job_meta_header, "errors": [], "targets": []})
        )

    if not publish_results:
        empty_results: list[Any] | dict[str, Any] = (
            [] if config.output.group_by == GroupBy.merge else {}
        )
        if budget is not None:
            budget.reserve_estimated_result_bytes(size_fn({"results": empty_results}))
        output["results"] = empty_results
    elif config.output.group_by == GroupBy.merge:
        if budget is not None:
            budget.reserve_estimated_result_bytes(size_fn({"results": []}))
        merged: list[Any] = []
        for result in all_results:
            source = url_host_label(result.url)
            source_count = 0
            if secret_values:
                source, source_count = redact_deployment_secrets_with_count(
                    source,
                    secret_values,
                )
            source_field_size = size_fn({"_source": source}) - 2
            data = result.data
            for start in range(0, len(data), _MERGE_RESERVE_CHUNK):
                chunk = data[start : start + _MERGE_RESERVE_CHUNK]
                chunk_bytes = 0
                for item in chunk:
                    if isinstance(item, dict):
                        if "_source" in item:
                            raise ValueError(
                                "Extracted record contains reserved merge field '_source'"
                            )
                        chunk_bytes += source_field_size + int(bool(item))
                        redaction_count += source_count
                if budget is not None and chunk_bytes:
                    budget.reserve_estimated_result_bytes(chunk_bytes)
                for item in chunk:
                    if isinstance(item, dict):
                        merged.append({**item, "_source": source})
                    else:
                        merged.append(item)
        output["results"] = merged
    else:
        grouped: dict[str, Any] = {}
        if budget is not None:
            budget.reserve_estimated_result_bytes(size_fn({"results": {}}))
        for result, details in zip(all_results, target_details, strict=True):
            base_key = url_host_label(result.url)
            if secret_values:
                base_key, key_count = redact_deployment_secrets_with_count(
                    base_key,
                    secret_values,
                )
                redaction_count += key_count
            group_key = _unique_result_group_key(grouped, base_key)
            if budget is not None:
                budget.reserve_estimated_result_bytes(
                    size_fn({group_key: {**details, "data": []}})
                )
            grouped[group_key] = {**details, "data": result.data}
        output["results"] = grouped

    if redaction_count:
        redaction_metadata = {"deployment_secret_matches": redaction_count}
        if budget is not None:
            budget.reserve_estimated_result_bytes(
                size_fn({"result_redaction": redaction_metadata})
            )
        output["result_redaction"] = redaction_metadata
    if budget is not None:
        budget.check_deadline()
    return output


def _redact_result_records(
    config: ScrapeConfig,
    all_results: list[TargetResult],
    *,
    budget: RunBudget,
    size_fn: Callable[[Any], int] = compact_json_size,
) -> int:
    """Redact records one at a time without retaining a second full result graph."""

    secret_values = config.resolved_secret_values
    if not secret_values:
        return 0
    redaction_count = 0
    for result in all_results:
        for index, item in enumerate(result.data):
            redacted_item, item_count = redact_deployment_secret_values(
                item,
                secret_values=secret_values,
            )
            # Only a replacement can change a record's serialized size.
            if item_count:
                growth = size_fn(redacted_item) - size_fn(item)
                if growth > 0:
                    budget.reserve_estimated_result_bytes(growth)
            result.data[index] = redacted_item
            redaction_count += item_count
    return redaction_count


def materialize_output_artifact(
    config: ScrapeConfig,
    all_results: list[TargetResult],
    job_id: str,
    final_status: JobStatus,
    all_errors: list[str],
    *,
    publish_results: bool,
    budget: RunBudget,
    now_fn: Callable[[], datetime] = utc_now,
    size_fn: Callable[[Any], int] = compact_json_size,
) -> dict[str, Any]:
    redaction_count = (
        _redact_result_records(config, all_results, budget=budget, size_fn=size_fn)
        if publish_results
        else 0
    )
    return format_output(
        config,
        all_results,
        job_id,
        final_status,
        all_errors,
        publish_results=publish_results,
        record_redaction_count=redaction_count,
        budget=budget,
        now_fn=now_fn,
        size_fn=size_fn,
    )
