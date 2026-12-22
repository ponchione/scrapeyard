"""Serialization helpers for API responses."""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel

from scrapeyard.api.response_models import (
    APICompatibility,
    ErrorRecordResponse,
    JobCreatedResponse,
    JobDetailResponse,
    JobRunResponse,
    JobSummaryResponse,
    ScheduleStateResponse,
)
from scrapeyard.engine.url_guard import (
    redact_sensitive_config_text,
    redact_userinfo_in_text,
    redact_userinfo_in_url,
)
from scrapeyard.models.job import ErrorRecord, Job, JobMetadata, JobRun, JobSummary

# Redacted job configs remembered by the SHA-256 of the stored config. Only
# configs up to the size limit are kept, so the cache stays under ~2 MiB.
_REDACTED_CONFIG_CACHE_ENTRIES = 32
_REDACTED_CONFIG_CACHE_MAX_CHARS = 64 * 1024
_redacted_configs: OrderedDict[str, str] = OrderedDict()


def _contract_datetime(value: Any) -> Any:
    if isinstance(value, str) and value.endswith("+00:00"):
        return value[:-6] + "Z"
    return value


def _fields(model: type[BaseModel], source: object, **values: Any) -> dict[str, Any]:
    """Return the fields *model* declares, from *values* or else from *source*."""
    fields = {
        name: values[name] if name in values else getattr(source, name)
        for name in model.model_fields
    }
    return {
        name: value.value if isinstance(value, Enum) else value
        for name, value in fields.items()
    }


def serialize_job_run(run: JobRun) -> dict[str, Any]:
    return _fields(JobRunResponse, run)


def serialize_job_summary(
    job: Job | JobSummary,
    *,
    run_count: int,
    last_run_at: datetime | None,
) -> dict[str, Any]:
    return _fields(JobSummaryResponse, job, run_count=run_count, last_run_at=last_run_at)


def lookup_redacted_job_config(config_hash: str) -> str | None:
    """Return a cached redacted config for *config_hash*, promoting it in LRU."""
    cached = _redacted_configs.get(config_hash)
    if cached is not None:
        _redacted_configs.move_to_end(config_hash)
    return cached


def _store_redacted_job_config(config_hash: str, redacted: str) -> None:
    if len(redacted) <= _REDACTED_CONFIG_CACHE_MAX_CHARS:
        _redacted_configs[config_hash] = redacted
        _redacted_configs.move_to_end(config_hash)
        if len(_redacted_configs) > _REDACTED_CONFIG_CACHE_ENTRIES:
            _redacted_configs.popitem(last=False)


async def redact_job_config(config_yaml: str, *, config_hash: str) -> str:
    """Return the stored config with secrets redacted, as GET /jobs/{id} shows it.

    Redaction parses and re-dumps the whole YAML (about 80 ms at 110 KB), so it
    runs in a thread. Clients poll this route, so small results are cached by
    the config's SHA-256; redaction depends on nothing else.
    """
    cached = lookup_redacted_job_config(config_hash)
    if cached is not None:
        return cached
    redacted = await asyncio.to_thread(redact_sensitive_config_text, config_yaml)
    _store_redacted_job_config(config_hash, redacted)
    return redacted


def serialize_job_detail(
    job: Job,
    *,
    redacted_config_yaml: str,
    runs: list[JobRun],
    run_count: int,
    last_run_at: datetime | None,
    next_run_at: datetime | None,
) -> dict[str, Any]:
    return _fields(
        JobDetailResponse,
        job,
        config_yaml=redacted_config_yaml,
        runs=[serialize_job_run(run) for run in runs],
        run_count=run_count,
        last_run_at=last_run_at,
        next_run_at=next_run_at,
    )


def serialize_error_record(error: ErrorRecord) -> dict[str, Any]:
    return _fields(
        ErrorRecordResponse,
        error,
        target_url=redact_userinfo_in_url(error.target_url),
        error_message=(
            None if error.error_message is None else redact_userinfo_in_text(error.error_message)
        ),
        budget=None if error.budget is None else error.budget.model_dump(mode="json"),
    )


def serialize_job_created(job: Job) -> dict[str, Any]:
    return _fields(JobCreatedResponse, job, schedule=job.schedule_cron)


def serialize_schedule_state(job: Job | JobMetadata) -> dict[str, Any]:
    """Serialize the persisted future-run configuration identity."""

    config_hash = (
        job.config_hash
        if isinstance(job, JobMetadata)
        else hashlib.sha256(job.config_yaml.encode("utf-8")).hexdigest()
    )
    return _fields(ScheduleStateResponse, job, config_hash=config_hash)


def serialize_result_response(
    job_id: str,
    *,
    run_id: str,
    status: str,
    artifact: Any,
    compatibility: APICompatibility = APICompatibility.v1,
) -> dict[str, Any]:
    if compatibility is APICompatibility.legacy_v0:
        return {
            "job_id": job_id,
            "run_id": run_id,
            "status": status,
            "results": artifact,
        }
    if (
        isinstance(artifact, dict)
        and artifact.get("job_id") == job_id
        and "results" in artifact
        and isinstance(artifact.get("targets"), list)
    ):
        stored_targets = artifact.get("targets") or []
        targets = stored_targets
        if any(
            isinstance(target, dict) and "observed_count" not in target
            for target in stored_targets
        ):
            targets = list(stored_targets)
            for index, target in enumerate(targets):
                if isinstance(target, dict) and "observed_count" not in target:
                    normalized = dict(target)
                    normalized["observed_count"] = normalized.get("count", 0)
                    targets[index] = normalized
        return {
            "job_id": job_id,
            "run_id": run_id,
            "status": status,
            "completed_at": _contract_datetime(artifact.get("completed_at")),
            **{
                key: artifact[key]
                for key in ("project", "name", "config_hash", "page_cache", "result_redaction")
                if key in artifact
            },
            "errors": artifact.get("errors") or [],
            "targets": targets,
            "budget_error": artifact.get("budget_error"),
            "run_budget": artifact.get("run_budget"),
            "results": artifact["results"],
        }
    return {
        "job_id": job_id,
        "run_id": run_id,
        "status": status,
        "completed_at": None,
        "errors": [],
        "targets": [],
        "budget_error": None,
        "run_budget": None,
        "results": artifact,
    }
