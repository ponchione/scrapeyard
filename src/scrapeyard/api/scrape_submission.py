"""Service helpers for ad-hoc scrape submission policy."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from scrapeyard.common.ids import generate_run_id
from scrapeyard.common.paths import MAX_PATH_PART_BYTES, safe_path_part
from scrapeyard.common.qualification import qualification_checkpoint
from scrapeyard.common.time import utc_now
from scrapeyard.config.schema import ExecutionMode, FetcherType
from scrapeyard.models.job import Job, JobStatus
from scrapeyard.queue.pool import WorkerPool
from scrapeyard.storage.job_store import DuplicateJobError
from scrapeyard.storage.protocols import JobStore
from scrapeyard.storage.types import IdempotentJobAction

_ADHOC_JOB_SAVE_ATTEMPTS = 5
_RESULT_BEARING_STATUSES = frozenset(
    {JobStatus.complete, JobStatus.partial, JobStatus.failed}
)


@dataclass(frozen=True, slots=True)
class ScrapeSubmission:
    job_id: str
    run_id: str
    status: str
    completed: bool
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class IdempotencyContext:
    """Opaque caller/key digests used to scope durable deduplication."""

    caller_scope: str
    key_digest: str


class IdempotencyConflictError(RuntimeError):
    """Raised when one caller reuses a live key for different YAML."""


async def submit_scrape_job(
    *,
    config_yaml: str,
    config: Any,
    job_store: JobStore,
    worker_pool: WorkerPool,
    sync_timeout_seconds: int,
    sync_poll_delay_seconds: float,
    idempotency: IdempotencyContext | None = None,
    idempotency_retention_hours: int = 24,
    config_hash: str,
) -> ScrapeSubmission:
    wait_for_completion = should_wait_for_completion(config)
    job, should_enqueue, replayed = await _save_adhoc_job(
        config_yaml=config_yaml,
        config=config,
        job_store=job_store,
        idempotency=idempotency,
        response_mode="sync" if wait_for_completion else "async",
        idempotency_retention_hours=idempotency_retention_hours,
        config_hash=config_hash,
    )
    submitted_run_id = _require_run_id(job)

    if should_enqueue:
        try:
            await worker_pool.enqueue(
                job.job_id,
                priority=config.execution.priority.value,
                run_id=submitted_run_id,
            )
            qualification_checkpoint("after_enqueue_before_claim")
        except Exception:
            # Acceptance and a replayed POST read the receipt from the moment
            # the job committed, so either may already have reported this run.
            # A submission with a receipt is left to the stale-queue
            # reconciler, as a crash here leaves it; only one nobody can find
            # again is removed.
            if idempotency is None:
                with suppress(Exception):
                    await job_store.rollback_queued_submission(job.job_id, submitted_run_id)
            raise

    if not wait_for_completion:
        return ScrapeSubmission(
            job_id=job.job_id,
            run_id=submitted_run_id,
            status=job.status.value,
            completed=False,
            replayed=replayed,
        )

    status = await wait_for_terminal_status(
        job.job_id,
        job_store=job_store,
        timeout_seconds=sync_timeout_seconds,
        poll_delay_seconds=sync_poll_delay_seconds,
    )
    return ScrapeSubmission(
        job_id=job.job_id,
        run_id=submitted_run_id,
        status=status.value,
        completed=status in _RESULT_BEARING_STATUSES,
        replayed=replayed,
    )


async def _save_adhoc_job(
    *,
    config_yaml: str,
    config: Any,
    job_store: JobStore,
    idempotency: IdempotencyContext | None,
    response_mode: str,
    idempotency_retention_hours: int,
    config_hash: str,
) -> tuple[Job, bool, bool]:
    last_duplicate: DuplicateJobError | None = None
    for _ in range(_ADHOC_JOB_SAVE_ATTEMPTS):
        job = Job(
            job_id=str(uuid.uuid4()),
            project=config.project,
            name=_adhoc_job_name(config.name),
            config_yaml=config_yaml,
            updated_at=utc_now(),
            current_run_id=generate_run_id(),
            current_trigger="adhoc",
        )
        try:
            if idempotency is None:
                await job_store.save_job(job)
                return job, True, False
            outcome = await job_store.create_idempotent_job(
                job,
                caller_scope=idempotency.caller_scope,
                key_digest=idempotency.key_digest,
                request_hash=config_hash,
                response_mode=response_mode,
                expires_at=job.created_at + timedelta(hours=idempotency_retention_hours),
            )
        except DuplicateJobError as exc:
            last_duplicate = exc
            continue
        if outcome.action is IdempotentJobAction.conflict:
            raise IdempotencyConflictError
        if outcome.action is IdempotentJobAction.matched:
            return outcome.job, False, True
        return outcome.job, True, False
    if last_duplicate is not None:
        raise last_duplicate
    raise RuntimeError("Unable to save ad-hoc job")


def _require_run_id(job: Job) -> str:
    if job.current_run_id is None:
        raise RuntimeError("Ad-hoc submission is missing its persisted run ID")
    return job.current_run_id


def _adhoc_job_name(config_name: str) -> str:
    """Return a unique ad-hoc job name that remains safe as one path segment."""
    config_name = safe_path_part(config_name, label="config name")
    suffix = f"-{uuid.uuid4().hex[:8]}"
    max_base_bytes = MAX_PATH_PART_BYTES - len(suffix.encode("utf-8"))
    base = config_name.encode("utf-8")[:max_base_bytes].decode("utf-8", errors="ignore")
    return safe_path_part(f"{base}{suffix}", label="ad-hoc job name")


def should_wait_for_completion(config: Any) -> bool:
    """Determine if a scrape should wait on queued completion."""
    if config.execution.mode == ExecutionMode.sync:
        return True
    if config.execution.mode == ExecutionMode.async_:
        return False
    targets = config.resolved_targets()
    return bool(
        len(targets) == 1
        and targets[0].pagination is None
        and targets[0].fetcher == FetcherType.basic
    )


async def wait_for_terminal_status(
    job_id: str,
    *,
    job_store: JobStore,
    timeout_seconds: float,
    poll_delay_seconds: float,
) -> JobStatus:
    """Poll an ad-hoc job until its only run ends or the wait expires.

    The status in jobs.db is set after the result is stored, so a terminal
    status also means the artifact can be read. A job deleted meanwhile reads
    as cancelled.
    """

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        try:
            status = (await job_store.get_job_metadata(job_id)).status
        except KeyError:
            return JobStatus.cancelled
        remaining = deadline - loop.time()
        if status not in {JobStatus.queued, JobStatus.running} or remaining <= 0:
            return status
        await asyncio.sleep(min(poll_delay_seconds, remaining))
