"""API routes for scrape, jobs, results, and errors (spec section 4.1)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError
from yaml import YAMLError

from scrapeyard.api.auth import (
    AuthenticatedCaller,
    AuthScope,
    authorize_request,
    get_authenticated_caller,
)
from scrapeyard.api.dependencies import (
    get_domain_guard,
    get_error_store,
    get_job_store,
    get_result_response_thread_pool,
    get_result_store,
    get_scheduler,
    get_worker_pool,
)
from scrapeyard.api.job_lifecycle import (
    JobLifecycleRequestError,
    cancel_current_job,
    delete_reserved_job,
)
from scrapeyard.api.query_parsing import parse_error_filters
from scrapeyard.api.response_models import (
    ERROR_RESPONSES,
    PAGINATION_HEADERS,
    APICompatibility,
    DomainGuardResponse,
    ErrorRecordResponse,
    ExactRunResponse,
    JobCreatedResponse,
    JobDetailResponse,
    JobSummaryResponse,
    LegacyResultResponse,
    ManualTriggerResponse,
    QueuedSubmissionResponse,
    ResultResponse,
    ScheduleStateResponse,
    SubmissionReceiptResponse,
)
from scrapeyard.api.response_utils import (
    apply_paginated_list_response,
    json_response,
    no_content_response,
    raise_json_error,
)
from scrapeyard.api.result_responses import (
    ResultResponseSizeExceeded,
    encoded_result_response,
)
from scrapeyard.api.scrape_submission import (
    IdempotencyConflictError,
    IdempotencyContext,
    submit_scrape_job,
)
from scrapeyard.api.serializers import (
    lookup_redacted_job_config,
    redact_job_config,
    serialize_error_record,
    serialize_job_created,
    serialize_job_detail,
    serialize_job_summary,
    serialize_schedule_state,
    serialize_scrape_queued,
)
from scrapeyard.api.transport_policy import (
    enforce_submission_page_cache_policy,
    enforce_submission_transport_policy,
)
from scrapeyard.common.settings import get_settings
from scrapeyard.common.time import utc_now
from scrapeyard.common.yaml import MAX_YAML_NESTING
from scrapeyard.config.loader import load_config_mapping, parse_config_project
from scrapeyard.config.schema import ScrapeConfig
from scrapeyard.engine.domain_guard import DomainGuard, normalize_guard_host
from scrapeyard.engine.url_guard import redact_userinfo_in_text
from scrapeyard.models.job import Job, JobMetadata, JobStatus
from scrapeyard.queue.pool import WorkerPool
from scrapeyard.scheduler.cron import (
    ManualTriggerConflictError,
    ScheduledJobLifecycleError,
    SchedulerService,
    SchedulerUnavailableError,
)
from scrapeyard.storage.job_store import AdmissionCapacityError, DuplicateJobError
from scrapeyard.storage.protocols import ErrorStore, JobStore, ResultStore
from scrapeyard.storage.secret_envelope import SecretKeyConfigurationError
from scrapeyard.storage.types import (
    ResultArtifactReadError,
    ResultMetadata,
    ScheduledJobMutationAction,
    ScheduledJobMutationOutcome,
)

router = APIRouter(responses=ERROR_RESPONSES)
logger = logging.getLogger(__name__)
# SQLite binds OFFSET as a signed 64-bit integer; a larger value is a client
# error, not a database failure.
_MAX_LIST_OFFSET = 2**63 - 1


def _optional_store_method(store: Any, name: str) -> Callable[..., Any] | None:
    """Return an optional concrete-store fast-path method without triggering mock synthesis."""
    if name in getattr(store, "__dict__", ()):
        attr = store.__dict__[name]
        return attr if callable(attr) else None
    if hasattr(type(store), name):
        attr = getattr(store, name)
        return attr if callable(attr) else None
    return None


def _register_schedule_snapshot(
    scheduler: SchedulerService,
    job: Job | JobMetadata,
) -> None:
    if job.schedule_cron is None:
        raise RuntimeError("Scheduled job snapshot is missing its cron expression")
    scheduler.register_job(
        job.job_id,
        job.schedule_cron,
        timezone_name=job.schedule_timezone,
        enabled=job.schedule_enabled,
        failure_code=job.schedule_failure_code,
    )


async def _apply_scheduler_mutation(
    outcome: ScheduledJobMutationOutcome,
    *,
    job_store: JobStore,
    scheduler: SchedulerService,
) -> Job | JobMetadata:
    if outcome.action is ScheduledJobMutationAction.missing:
        raise_json_error(404, "Scheduled job not found")
    if outcome.action is ScheduledJobMutationAction.not_scheduled:
        raise_json_error(409, "Job is not a scheduled job")
    if outcome.action is ScheduledJobMutationAction.project_conflict:
        raise_json_error(409, "A scheduled job's project cannot be changed")
    if outcome.action is ScheduledJobMutationAction.active_conflict:
        raise_json_error(409, "Scheduled config cannot change while a run is queued or active")
    if outcome.action is ScheduledJobMutationAction.lifecycle_conflict:
        raise_json_error(409, "Cancelled or deleting jobs cannot change schedule state")
    previous = outcome.previous
    current = outcome.current
    if previous is None or current is None:
        raise RuntimeError("Scheduled job mutation returned no state snapshot")
    try:
        _register_schedule_snapshot(scheduler, current)
    except Exception as exc:
        restored = await job_store.restore_scheduled_job(current, previous)
        if not restored:
            logger.critical(
                "Schedule compensation lost database ownership job_id=%s "
                "error_type=%s recovery_action=operator_reconcile",
                current.job_id,
                type(exc).__name__,
            )
            raise_json_error(503, "Schedule update failed and requires operator reconciliation")
        try:
            _register_schedule_snapshot(scheduler, previous)
        except Exception as restore_exc:
            logger.critical(
                "Schedule compensation failed to restore local scheduler job_id=%s "
                "error_type=%s recovery_action=restart_from_database",
                current.job_id,
                type(restore_exc).__name__,
            )
            raise_json_error(503, "Schedule update failed; restart scheduler from database state")
        logger.error(
            "Schedule update failed and was compensated job_id=%s "
            "error_type=%s recovery_action=restored_persisted_state",
            current.job_id,
            type(exc).__name__,
        )
        raise_json_error(503, "Schedule update failed; persisted state was restored")
    return current


@dataclass(frozen=True)
class ParsedYamlConfig:
    config_yaml: str
    config: ScrapeConfig
    config_hash: str


class _ProjectUnauthorizedError(Exception):
    def __init__(self, project: str) -> None:
        self.project = project
        super().__init__(project)


def _decode_and_load_yaml_config(
    body: bytes,
    caller: AuthenticatedCaller,
) -> ParsedYamlConfig:
    config_yaml = body.decode("utf-8")
    config_hash = hashlib.sha256(body).hexdigest()
    data, project = parse_config_project(config_yaml)
    if not caller.permits_project(project):
        raise _ProjectUnauthorizedError(project)
    config = load_config_mapping(data)
    return ParsedYamlConfig(config_yaml=config_yaml, config=config, config_hash=config_hash)


def _is_yaml_request(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/x-yaml"


def _format_validation_error(exc: ValidationError) -> str:
    messages: list[str] = []
    for error in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(part) for part in error.get("loc", ())) or "config"
        message = redact_userinfo_in_text(str(error.get("msg") or "Invalid value"))
        messages.append(f"{loc}: {message}")
    return "; ".join(messages) or "Validation failed"


def _format_yaml_error(exc: YAMLError) -> str:
    problem = getattr(exc, "problem", None)
    mark = getattr(exc, "problem_mark", None)
    if problem:
        location = ""
        if mark is not None:
            location = f" at line {mark.line + 1}, column {mark.column + 1}"
        return f"YAML parse error{location}: {redact_userinfo_in_text(str(problem))}"
    return redact_userinfo_in_text(str(exc)) or "YAML parse error"


def _format_config_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return _format_validation_error(exc)
    if isinstance(exc, YAMLError):
        return _format_yaml_error(exc)
    return redact_userinfo_in_text(str(exc)) or type(exc).__name__


async def _read_valid_yaml_config(
    request: Request,
    *,
    scope: AuthScope,
) -> ParsedYamlConfig:
    if not _is_yaml_request(request):
        raise_json_error(415, "Content-Type must be application/x-yaml")
    caller = authorize_request(request, scope)
    try:
        body = await request.body()
        parsed = await asyncio.to_thread(_decode_and_load_yaml_config, body, caller)
        settings = get_settings()
        enforce_submission_transport_policy(
            parsed.config,
            caller=caller,
            settings=settings,
        )
        enforce_submission_page_cache_policy(parsed.config, settings=settings)
    except _ProjectUnauthorizedError as exc:
        authorize_request(request, scope, project=exc.project)
        raise AssertionError("unreachable") from None  # pragma: no cover
    except RecursionError:
        raise_json_error(
            422,
            f"Invalid config: YAML nesting exceeds {MAX_YAML_NESTING} levels",
        )
    except (UnicodeDecodeError, ValidationError, TypeError, ValueError, YAMLError) as exc:
        raise_json_error(422, f"Invalid config: {_format_config_error(exc)}")
    return parsed


def _resolve_admin_read_limit(limit: int | None) -> int:
    settings = get_settings()
    resolved_limit = limit or settings.admin_read_default_limit
    if resolved_limit > settings.admin_read_max_limit:
        raise_json_error(
            400,
            f"Invalid 'limit': {resolved_limit}. "
            f"Maximum is {settings.admin_read_max_limit}.",
        )
    return resolved_limit


async def _get_job_metadata_or_404(job_store: JobStore, job_id: str) -> JobMetadata:
    try:
        return await job_store.get_job_metadata(job_id)
    except KeyError:
        raise_json_error(404, f"Job {job_id!r} not found")


def _require_job_project(request: Request, project: str, job_id: str) -> None:
    """Answer another project's job as an absent one.

    A 403 naming the project would confirm the job exists and say whose it is.
    """
    if not get_authenticated_caller(request).permits_project(project):
        raise_json_error(404, f"Job {job_id!r} not found")


def _queued_scrape_response(
    job_id: str,
    *,
    run_id: str,
    status: str,
    poll_url: str,
    replayed: bool = False,
) -> Response:
    response = json_response(
        202,
        serialize_scrape_queued(
            job_id,
            run_id=run_id,
            status=status,
            poll_url=poll_url,
        ),
    )
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return response


def _idempotency_context(
    request: Request,
    *,
    max_bytes: int,
) -> IdempotencyContext | None:
    values = [
        value
        for name, value in request.scope.get("headers", [])
        if name.lower() == b"idempotency-key"
    ]
    if not values:
        return None
    if len(values) != 1:
        raise_json_error(400, "Provide exactly one Idempotency-Key header")
    raw_key = values[0]
    if not raw_key or len(raw_key) > max_bytes:
        raise_json_error(
            400,
            f"Idempotency-Key must contain 1 to {max_bytes} ASCII bytes",
        )
    if any(byte < 0x21 or byte > 0x7E for byte in raw_key):
        raise_json_error(400, "Idempotency-Key must contain visible ASCII characters")
    caller_scope = getattr(request.state, "caller_identity", "unauthenticated")
    return IdempotencyContext(
        caller_scope=caller_scope,
        key_digest=hashlib.sha256(raw_key).hexdigest(),
    )


@router.get("/scrape/acceptance", response_model=SubmissionReceiptResponse)
async def get_submission_acceptance(
    request: Request,
    job_store: JobStore = Depends(get_job_store),
) -> Any:
    """Recover this caller's acceptance without resubmitting an uncertain request."""
    authorize_request(request, AuthScope.submit)
    context = _idempotency_context(request, max_bytes=get_settings().idempotency_key_max_bytes)
    if context is None:
        raise_json_error(400, "Idempotency-Key is required for acceptance lookup")
    receipt = await job_store.get_submission_receipt(context.caller_scope, context.key_digest, utc_now())
    if receipt is None:
        raise_json_error(404, "Submission acceptance is unavailable; this does not authorize resubmission")
    authorize_request(request, AuthScope.submit, project=str(receipt["project"]))
    return receipt


@router.post(
    "/scrape",
    response_model=LegacyResultResponse | ResultResponse,
    responses={202: {"model": QueuedSubmissionResponse}},
)
async def scrape(
    request: Request,
    compatibility: APICompatibility = Query(APICompatibility.v1),
    job_store: JobStore = Depends(get_job_store),
    result_store: ResultStore = Depends(get_result_store),
    worker_pool: WorkerPool = Depends(get_worker_pool),
) -> Response:
    """Submit an ad-hoc scrape request."""
    authorize_request(request, AuthScope.submit)
    parsed = await _read_valid_yaml_config(request, scope=AuthScope.submit)
    config_yaml = parsed.config_yaml
    config = parsed.config

    settings = get_settings()
    idempotency = _idempotency_context(
        request,
        max_bytes=settings.idempotency_key_max_bytes,
    )
    try:
        submission = await submit_scrape_job(
            config_yaml=config_yaml,
            config=config,
            job_store=job_store,
            worker_pool=worker_pool,
            sync_timeout_seconds=settings.sync_timeout_seconds,
            sync_poll_delay_seconds=settings.sync_poll_delay_seconds,
            idempotency=idempotency,
            idempotency_retention_hours=settings.idempotency_retention_hours,
            config_hash=parsed.config_hash,
        )
    except IdempotencyConflictError:
        raise_json_error(409, "Idempotency-Key was already used with different request content")
    except (AdmissionCapacityError, MemoryError):
        raise HTTPException(
            503, "Server at capacity — try again later", headers={"Retry-After": "5"},
        ) from None

    if not submission.completed:
        return _queued_scrape_response(
            submission.job_id,
            run_id=submission.run_id,
            status=submission.status,
            poll_url=f"/results/{submission.job_id}",
            replayed=submission.replayed,
        )

    response_pool = get_result_response_thread_pool()
    async with response_pool.request_capacity() as slot:
        try:
            payload = await result_store.get_result(
                submission.job_id,
                run_id=submission.run_id,
            )
        except (KeyError, FileNotFoundError, ResultArtifactReadError):
            raise_json_error(404, "Completed result artifact is no longer available")
        try:
            response = await encoded_result_response(
                request,
                pool=response_pool,
                slot=slot,
                job_id=submission.job_id,
                run_id=submission.run_id,
                status=submission.status,
                artifact=payload.data,
                compatibility=compatibility,
                max_bytes=2 * settings.run_max_serialized_result_bytes,
            )
        except ResultResponseSizeExceeded:
            raise_json_error(500, "Result response exceeds the configured response size ceiling")
    if submission.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return response


@router.post("/jobs", status_code=201, response_model=JobCreatedResponse)
async def create_job(
    request: Request,
    job_store: JobStore = Depends(get_job_store),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> Any:
    """Create a scheduled job. Requires a schedule block in the config."""
    authorize_request(request, AuthScope.schedule_admin)
    parsed = await _read_valid_yaml_config(request, scope=AuthScope.schedule_admin)
    config_yaml = parsed.config_yaml
    config = parsed.config

    if config.schedule is None:
        raise_json_error(400, "A 'schedule' block is required for POST /jobs")

    job = Job(
        job_id=str(uuid.uuid4()),
        project=config.project,
        name=config.name,
        config_yaml=config_yaml,
        schedule_cron=config.schedule.cron,
        schedule_timezone=config.schedule.timezone,
        schedule_enabled=config.schedule.enabled,
    )
    try:
        await job_store.save_job(job)
    except DuplicateJobError as exc:
        raise_json_error(409, f"Job name {exc.name!r} already exists in project {exc.project!r}")

    try:
        _register_schedule_snapshot(scheduler, job)
    except Exception as exc:
        scheduler.remove_job(job.job_id)
        rolled_back = await job_store.rollback_scheduled_job_creation(job.job_id)
        if not rolled_back:
            logger.critical(
                "Scheduled creation compensation lost ownership job_id=%s "
                "error_type=%s recovery_action=operator_reconcile",
                job.job_id,
                type(exc).__name__,
            )
            raise_json_error(503, "Schedule registration failed and requires reconciliation")
        logger.error(
            "Scheduled creation failed and was compensated job_id=%s "
            "error_type=%s recovery_action=rolled_back_creation",
            job.job_id,
            type(exc).__name__,
        )
        raise_json_error(503, "Schedule registration failed; job creation was rolled back")
    return serialize_job_created(job)


@router.put("/jobs/{job_id}", response_model=ScheduleStateResponse)
async def update_job(
    job_id: str,
    request: Request,
    job_store: JobStore = Depends(get_job_store),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> Any:
    """Replace a scheduled job's future-run config and schedule atomically."""

    authorize_request(request, AuthScope.schedule_admin)
    existing = await _get_job_metadata_or_404(job_store, job_id)
    _require_job_project(request, existing.project, job_id)
    parsed = await _read_valid_yaml_config(request, scope=AuthScope.schedule_admin)
    config = parsed.config
    if config.schedule is None:
        raise_json_error(400, "A 'schedule' block is required for scheduled job updates")
    try:
        outcome = await job_store.update_scheduled_job(
            job_id,
            project=config.project,
            name=config.name,
            config_yaml=parsed.config_yaml,
            schedule_cron=config.schedule.cron,
            schedule_timezone=config.schedule.timezone,
            schedule_enabled=config.schedule.enabled,
            updated_at=utc_now(),
        )
    except DuplicateJobError as exc:
        raise_json_error(409, f"Job name {exc.name!r} already exists in project {exc.project!r}")
    current = await _apply_scheduler_mutation(
        outcome,
        job_store=job_store,
        scheduler=scheduler,
    )
    return serialize_schedule_state(current)


async def _set_schedule_enabled(
    job_id: str,
    *,
    request: Request,
    enabled: bool,
    job_store: JobStore,
    scheduler: SchedulerService,
) -> dict[str, Any]:
    authorize_request(request, AuthScope.schedule_admin)
    job = await _get_job_metadata_or_404(job_store, job_id)
    _require_job_project(request, job.project, job_id)
    outcome = await job_store.set_schedule_enabled(
        job_id,
        enabled=enabled,
        updated_at=utc_now(),
    )
    current = await _apply_scheduler_mutation(
        outcome,
        job_store=job_store,
        scheduler=scheduler,
    )
    return serialize_schedule_state(current)


@router.post("/jobs/{job_id}/pause", response_model=ScheduleStateResponse)
async def pause_job(
    job_id: str,
    request: Request,
    job_store: JobStore = Depends(get_job_store),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> dict[str, Any]:
    """Pause future cron fires without affecting an accepted current run."""

    return await _set_schedule_enabled(
        job_id,
        request=request,
        enabled=False,
        job_store=job_store,
        scheduler=scheduler,
    )


@router.post("/jobs/{job_id}/resume", response_model=ScheduleStateResponse)
async def resume_job(
    job_id: str,
    request: Request,
    job_store: JobStore = Depends(get_job_store),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> dict[str, Any]:
    """Resume future cron fires from persisted schedule state."""

    return await _set_schedule_enabled(
        job_id,
        request=request,
        enabled=True,
        job_store=job_store,
        scheduler=scheduler,
    )


@router.post(
    "/jobs/{job_id}/trigger",
    status_code=202,
    response_model=ManualTriggerResponse,
)
async def trigger_job(
    job_id: str,
    request: Request,
    job_store: JobStore = Depends(get_job_store),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> Any:
    """Queue an immediate manual run using the current persisted config version."""

    authorize_request(request, AuthScope.schedule_admin)
    job = await _get_job_metadata_or_404(job_store, job_id)
    _require_job_project(request, job.project, job_id)
    try:
        run_id, config_hash = await scheduler.trigger_job_now(job_id)
    except KeyError:
        raise_json_error(404, f"Job {job_id!r} not found")
    except (AdmissionCapacityError, MemoryError):
        raise HTTPException(
            503, "Server at capacity — try again later", headers={"Retry-After": "5"},
        ) from None
    except SchedulerUnavailableError as exc:
        raise_json_error(503, str(exc))
    except (ManualTriggerConflictError, ScheduledJobLifecycleError) as exc:
        raise_json_error(409, str(exc))
    except SecretKeyConfigurationError:
        # Its own handler reports the sanitized encryption failure.
        raise
    except Exception as exc:
        logger.error(
            "Manual trigger failed job_id=%s error_type=%s",
            job_id,
            type(exc).__name__,
        )
        raise_json_error(503, "Manual trigger could not be enqueued")
    return {
        "job_id": job_id,
        "run_id": run_id,
        "status": "queued",
        "trigger": "manual",
        "config_hash": config_hash,
        "poll_url": f"/results/{job_id}",
    }


@router.get(
    "/jobs",
    response_model=list[JobSummaryResponse],
    responses={200: {"headers": PAGINATION_HEADERS}},
)
async def list_jobs(
    request: Request,
    response: Response,
    project: str | None = Query(None),
    limit: int | None = Query(None, ge=1),
    offset: int = Query(0, ge=0, le=_MAX_LIST_OFFSET),
    job_store: JobStore = Depends(get_job_store),
) -> Any:
    """List jobs, optionally filtered by project."""
    caller = authorize_request(request, AuthScope.read, project=project)
    if caller.projects is not None and project is None:
        raise_json_error(403, "Project-scoped callers must provide a project filter")
    resolved_limit = _resolve_admin_read_limit(limit)

    rows = await job_store.list_jobs_with_stats(project, limit=resolved_limit + 1, offset=offset)
    rows = apply_paginated_list_response(response, rows=rows, limit=resolved_limit, offset=offset)
    return [
        serialize_job_summary(job, run_count=run_count, last_run_at=last_run_at)
        for job, run_count, last_run_at in rows
    ]


@router.get("/jobs/{job_id}", response_model=JobDetailResponse)
async def get_job(
    job_id: str,
    request: Request,
    job_store: JobStore = Depends(get_job_store),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> Any:
    """Get a single job by ID."""
    caller = authorize_request(request, AuthScope.read)
    fast_get = _optional_store_method(job_store, "get_job_with_stats_for_project")
    if fast_get is not None:
        try:
            (
                job,
                run_count,
                last_run_at,
                runs,
                cached_redacted,
                verified_hash,
            ) = await fast_get(
                job_id,
                allowed_projects=caller.projects,
                runs_limit=10,
                redacted_cache_lookup=lookup_redacted_job_config,
            )
        except KeyError:
            raise_json_error(404, f"Job {job_id!r} not found")
        redacted_config_yaml = (
            cached_redacted
            if cached_redacted is not None
            else await redact_job_config(job.config_yaml, config_hash=verified_hash or None)
        )
    else:
        if caller.projects is not None:
            get_project = _optional_store_method(job_store, "get_job_project")
            if get_project is not None:
                try:
                    project = await get_project(job_id)
                except KeyError:
                    raise_json_error(404, f"Job {job_id!r} not found")
                _require_job_project(request, project, job_id)
        try:
            job, run_count, last_run_at = await job_store.get_job_with_stats(job_id)
        except KeyError:
            raise_json_error(404, f"Job {job_id!r} not found")
        _require_job_project(request, job.project, job_id)
        runs = await job_store.get_job_runs(job_id, limit=10)
        redacted_config_yaml = await redact_job_config(job.config_yaml)

    next_run_at = scheduler.get_next_run_time(job_id)
    return serialize_job_detail(
        job,
        redacted_config_yaml=redacted_config_yaml,
        runs=runs,
        run_count=run_count,
        last_run_at=last_run_at,
        next_run_at=next_run_at,
    )


@router.get("/jobs/{job_id}/runs/{run_id}", response_model=ExactRunResponse)
async def get_exact_run(
    job_id: str,
    run_id: str,
    request: Request,
    job_store: JobStore = Depends(get_job_store),
) -> Any:
    """Read one immutable accepted run; unavailable history returns 404."""
    caller = authorize_request(request, AuthScope.read)
    fast_get = _optional_store_method(job_store, "get_job_run_state_for_project")
    if fast_get is not None:
        permitted_job, state = await fast_get(
            job_id,
            run_id,
            allowed_projects=caller.projects,
        )
        if not permitted_job:
            raise_json_error(404, f"Job {job_id!r} not found")
        if state is None:
            raise_json_error(404, "Exact run identity is unavailable")
        return state

    try:
        project = await job_store.get_job_project(job_id)
    except KeyError:
        raise_json_error(404, f"Job {job_id!r} not found")
    _require_job_project(request, project, job_id)
    state = await job_store.get_job_run_state(job_id, run_id)
    if state is None:
        raise_json_error(404, "Exact run identity is unavailable")
    return state


@router.delete("/jobs/{job_id}", status_code=204)
async def delete_job(
    job_id: str,
    request: Request,
    delete_results: bool = Query(False),
    job_store: JobStore = Depends(get_job_store),
    result_store: ResultStore = Depends(get_result_store),
    error_store: ErrorStore = Depends(get_error_store),
    scheduler: SchedulerService = Depends(get_scheduler),
    worker_pool: WorkerPool = Depends(get_worker_pool),
) -> Response:
    """Reserve or resume safe deletion of a terminal/cancelled job."""
    caller = authorize_request(request, AuthScope.delete)
    try:
        job = await job_store.get_job_metadata(job_id)
    except KeyError:
        job = None
    if job is None or not caller.permits_project(job.project):
        # An absent job's deletion is already done; another project's job must
        # read the same, and is left alone without acquiring a write lock.
        return no_content_response()
    try:
        await delete_reserved_job(
            job_id,
            delete_results=delete_results,
            job_store=job_store,
            result_store=result_store,
            error_store=error_store,
            worker_pool=worker_pool,
            scheduler=scheduler,
        )
    except JobLifecycleRequestError as exc:
        raise_json_error(exc.status_code, exc.message)
    return no_content_response()


@router.post("/jobs/{job_id}/cancel", status_code=204)
async def cancel_job(
    job_id: str,
    request: Request,
    run_id: str | None = Query(None, min_length=1, max_length=256),
    job_store: JobStore = Depends(get_job_store),
    worker_pool: WorkerPool = Depends(get_worker_pool),
    scheduler: SchedulerService = Depends(get_scheduler),
) -> Response:
    """Cancel the current queued/running delivery and wait for quiescence."""
    caller = get_authenticated_caller(request)
    if run_id is None:
        # Cancelling without an exact run_id always requires delete scope;
        # enforce before the lookup so submit-only callers cannot probe existence.
        authorize_request(request, AuthScope.delete)
    elif not {AuthScope.submit, AuthScope.delete} & caller.scopes:
        # Before the lookup: a caller that may cancel nothing learns nothing.
        # submit is the least scope that may cancel an exact run.
        authorize_request(request, AuthScope.submit)
    job = await _get_job_metadata_or_404(job_store, job_id)
    _require_job_project(request, job.project, job_id)
    scope = AuthScope.delete
    if (
        run_id is not None
        and job.schedule_cron is None
        and AuthScope.delete not in caller.scopes
    ):
        # A caller that may start an ad-hoc run may stop that exact run. Whatever
        # currently owns a job, and any scheduled job (cancelling one disables
        # its schedule), still need delete.
        scope = AuthScope.submit
    authorize_request(request, scope)
    try:
        await cancel_current_job(
            job_id,
            expected_run_id=run_id,
            job_store=job_store,
            worker_pool=worker_pool,
            scheduler=scheduler,
        )
    except JobLifecycleRequestError as exc:
        raise_json_error(exc.status_code, exc.message)
    return no_content_response()


@router.get(
    "/results/{job_id}",
    response_model=LegacyResultResponse | ResultResponse,
    responses={202: {"model": QueuedSubmissionResponse}},
)
async def get_results(
    job_id: str,
    request: Request,
    latest: bool = Query(True),
    run_id: str | None = Query(None, min_length=1, max_length=256),
    compatibility: APICompatibility = Query(APICompatibility.v1),
    job_store: JobStore = Depends(get_job_store),
    result_store: ResultStore = Depends(get_result_store),
) -> Any:
    """Get results for a job."""
    caller = authorize_request(request, AuthScope.read)
    if run_id is None and not latest:
        raise_json_error(400, "Provide run_id when latest=false")

    try:
        job = await job_store.get_job_metadata(job_id)
    except KeyError:
        job = None
    if job is not None and not caller.permits_project(job.project):
        # Another project's live job reads as absent without touching results_meta.db.
        raise_json_error(404, f"No results found for job {job_id!r}")

    if (
        run_id is None
        and job is not None
        and job.current_run_id is not None
        and job.status in (JobStatus.queued, JobStatus.running)
    ):
        return _queued_scrape_response(
            job_id,
            run_id=job.current_run_id,
            status=job.status.value,
            poll_url=f"/jobs/{job_id}",
        )

    result_run_id = (
        run_id
        if run_id is not None
        else (None if job is None else job.current_run_id)
    )
    retained_metadata: ResultMetadata | None = None
    if job is None and caller.projects is not None:
        metadata = await result_store.get_result_metadata(job_id, result_run_id)
        if metadata is None or not caller.permits_project(metadata.project):
            # Retained-result ownership and absence intentionally share one
            # response so cross-project job/run IDs are not an enumeration oracle.
            raise_json_error(404, f"No results found for job {job_id!r}")
        retained_metadata = metadata
        result_run_id = metadata.run_id
    settings = get_settings()
    response_pool = get_result_response_thread_pool()
    async with response_pool.request_capacity() as slot:
        fast_get_result = (
            _optional_store_method(result_store, "get_result_for_metadata")
            if retained_metadata is not None
            else None
        )
        try:
            if fast_get_result is not None and retained_metadata is not None:
                payload = await fast_get_result(retained_metadata)
            else:
                payload = await result_store.get_result(job_id, run_id=result_run_id)
        except (KeyError, FileNotFoundError, ResultArtifactReadError):
            raise_json_error(404, f"No results found for job {job_id!r}")

        try:
            return await encoded_result_response(
                request,
                pool=response_pool,
                slot=slot,
                job_id=job_id,
                run_id=payload.run_id,
                status=payload.status,
                artifact=payload.data,
                compatibility=compatibility,
                max_bytes=2 * settings.run_max_serialized_result_bytes,
            )
        except ResultResponseSizeExceeded:
            raise_json_error(500, "Result response exceeds the configured response size ceiling")


@router.get(
    "/errors",
    response_model=list[ErrorRecordResponse],
    responses={200: {"headers": PAGINATION_HEADERS}},
)
async def get_errors(
    request: Request,
    response: Response,
    project: str | None = Query(None),
    job_id: str | None = Query(None),
    since: str | None = Query(None),
    error_type: str | None = Query(None),
    limit: int | None = Query(None, ge=1),
    offset: int = Query(0, ge=0, le=_MAX_LIST_OFFSET),
    error_store: ErrorStore = Depends(get_error_store),
) -> Any:
    """Query error records with optional filters."""
    caller = authorize_request(request, AuthScope.read, project=project)
    if caller.projects is not None and project is None:
        raise_json_error(403, "Project-scoped callers must provide a project filter")
    resolved_limit = _resolve_admin_read_limit(limit)
    filters = parse_error_filters(
        project=project,
        job_id=job_id,
        since=since,
        error_type=error_type,
    )
    errors = await error_store.query_errors(filters, limit=resolved_limit + 1, offset=offset)
    errors = apply_paginated_list_response(response, rows=errors, limit=resolved_limit, offset=offset)
    return [serialize_error_record(error) for error in errors]


def _authorize_domain_guard_admin(request: Request, host: str) -> str:
    caller = authorize_request(request, AuthScope.transport_admin)
    if caller.projects is not None:
        raise_json_error(403, "Domain guard state is global; project-scoped callers cannot manage it")
    try:
        return normalize_guard_host(host)
    except ValueError as exc:
        raise_json_error(400, str(exc))


async def _domain_guard_response(guard: DomainGuard, host: str) -> dict[str, Any]:
    settings = get_settings()
    status = await guard.status(host)
    return status.as_dict(
        daily_page_limit=settings.domain_daily_page_limit,
        cooldown_seconds=settings.domain_denial_cooldown_seconds,
    )


@router.get("/domains/{host}/guard", response_model=DomainGuardResponse)
async def get_domain_guard_state(
    host: str,
    request: Request,
    guard: DomainGuard = Depends(get_domain_guard),
) -> dict[str, Any]:
    """Show a host's page count for the current UTC day and any denial cooldown."""

    normalized = _authorize_domain_guard_admin(request, host)
    return await _domain_guard_response(guard, normalized)


@router.delete("/domains/{host}/guard", response_model=DomainGuardResponse)
async def clear_domain_guard_state(
    host: str,
    request: Request,
    guard: DomainGuard = Depends(get_domain_guard),
) -> dict[str, Any]:
    """Clear a host's denial cooldown and today's page count."""

    normalized = _authorize_domain_guard_admin(request, host)
    await guard.clear(normalized)
    logger.info("Domain guard cleared for host=%s", normalized)
    return await _domain_guard_response(guard, normalized)
