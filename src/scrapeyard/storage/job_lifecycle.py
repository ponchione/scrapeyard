"""Core job CRUD, schedules, cancellation, and deletion mixin for jobs.db."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import cast

import aiosqlite

from scrapeyard.common.dt import fmt_dt, parse_dt
from scrapeyard.common.settings import get_settings
from scrapeyard.models.job import Job, JobMetadata, JobRun, JobStatus, JobSummary
from scrapeyard.queue.memory import memory_headroom_mb
from scrapeyard.storage.job_rows import (
    JOB_COLUMNS,
    JOB_METADATA_COLUMNS,
    JOB_RUN_COLUMNS,
    PROJECT_SUMMARY_QUERY,
    SCHEDULED_JOBS_QUERY,
    _JobStoreBase,
    build_list_jobs_with_stats_query,
    row_to_job,
    row_to_job_metadata,
    row_to_job_run,
    row_to_job_summary_with_stats,
    row_to_job_with_stats,
    row_to_project_summary,
    row_to_schedule_state,
    select_columns,
)
from scrapeyard.storage.secret_envelope import (
    EncryptionKeyring,
    envelope_key_id,
    protect_text,
)
from scrapeyard.storage.types import (
    AdmissionCapacityError,
    CancellationAction,
    CancellationOutcome,
    DeletionFinalizationAction,
    DeletionFinalizationOutcome,
    DeletionReservationAction,
    DeletionReservationOutcome,
    DuplicateJobError,
    IdempotentJobAction,
    IdempotentJobOutcome,
    ScheduledJobMutationAction,
    ScheduledJobMutationOutcome,
    is_duplicate_job_integrity_error,
)

OFFLOAD_CRYPTO_THRESHOLD_CHARS = 16 * 1024
_OFFLOAD_CRYPTO_THRESHOLD_CHARS = OFFLOAD_CRYPTO_THRESHOLD_CHARS
VERIFIED_JOB_CONFIG_CACHE_ENTRIES = 512
_SCHEDULE_FAILURE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def sha256_text_async(text: str) -> str:
    if len(text) >= _OFFLOAD_CRYPTO_THRESHOLD_CHARS:
        return await asyncio.to_thread(sha256_text, text)
    return sha256_text(text)


def prepare_config_crypto(
    config_yaml: str,
    *,
    job_purpose: str,
    snapshot_purpose: str | None = None,
) -> tuple[str, str, str | None]:
    config_hash = sha256_text(config_yaml)
    protected_primary = protect_text(config_yaml, purpose=job_purpose)
    protected_snapshot = (
        None if snapshot_purpose is None else protect_text(config_yaml, purpose=snapshot_purpose)
    )
    return config_hash, protected_primary, protected_snapshot


async def prepare_config_crypto_async(
    config_yaml: str,
    *,
    job_purpose: str,
    snapshot_purpose: str | None = None,
) -> tuple[str, str, str | None]:
    if len(config_yaml) >= _OFFLOAD_CRYPTO_THRESHOLD_CHARS:
        return await asyncio.to_thread(
            prepare_config_crypto,
            config_yaml,
            job_purpose=job_purpose,
            snapshot_purpose=snapshot_purpose,
        )
    return prepare_config_crypto(
        config_yaml, job_purpose=job_purpose, snapshot_purpose=snapshot_purpose
    )


async def check_admission(db: aiosqlite.Connection) -> None:
    """Check the just-reserved run inside its write transaction."""

    settings = get_settings()
    cursor = await db.execute(
        """SELECT COUNT(*) FROM jobs
           WHERE status IN ('queued', 'running') AND current_run_id IS NOT NULL"""
    )
    row = await cursor.fetchone()
    assert row is not None
    if row[0] > settings.workers_max_accepted_runs:
        raise AdmissionCapacityError("backlog")
    if memory_headroom_mb(settings.workers_memory_limit_mb) <= 0:
        raise AdmissionCapacityError("memory")


async def _get_job_in_db(db: aiosqlite.Connection, job_id: str) -> Job | None:
    cursor = await db.execute(
        f"SELECT {select_columns(JOB_COLUMNS)} FROM jobs WHERE job_id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    return None if row is None else row_to_job(cast(Mapping[str, object], row))


async def row_to_job_async(row: Mapping[str, object]) -> Job:
    if len(str(row["config_yaml"])) >= OFFLOAD_CRYPTO_THRESHOLD_CHARS:
        return await asyncio.to_thread(row_to_job, row)
    return row_to_job(row)


async def row_to_job_with_stats_async(
    row: Mapping[str, object],
) -> tuple[Job, int, datetime | None]:
    if len(str(row["config_yaml"])) >= OFFLOAD_CRYPTO_THRESHOLD_CHARS:
        return await asyncio.to_thread(row_to_job_with_stats, row)
    return row_to_job_with_stats(row)


def _row_to_job_without_decrypt(row: Mapping[str, object], *, config_yaml: str = "") -> Job:
    created_at = parse_dt(cast(str | None, row["created_at"]))
    if created_at is None:
        raise ValueError("Job row is missing created_at")
    delete_on_delete = row.get("delete_results_on_delete")
    return Job(
        job_id=cast(str, row["job_id"]),
        project=cast(str, row["project"]),
        name=cast(str, row["name"]),
        status=JobStatus(cast(str, row["status"])),
        config_yaml=config_yaml,
        created_at=created_at,
        updated_at=parse_dt(cast(str | None, row["updated_at"])),
        schedule_cron=cast(str | None, row["schedule_cron"]),
        schedule_timezone=cast(str, row.get("schedule_timezone") or "UTC"),
        schedule_enabled=bool(row["schedule_enabled"]),
        current_run_id=cast(str | None, row["current_run_id"]),
        current_trigger=cast(str | None, row.get("current_trigger")),
        deletion_requested_at=parse_dt(cast(str | None, row.get("deletion_requested_at"))),
        delete_results_on_delete=(
            None if delete_on_delete is None else bool(delete_on_delete)
        ),
        schedule_failure_at=parse_dt(cast(str | None, row.get("schedule_failure_at"))),
        schedule_failure_code=cast(str | None, row.get("schedule_failure_code")),
        schedule_consecutive_failures=cast(
            int, row.get("schedule_consecutive_failures") or 0
        ),
    )


async def fetch_job_with_stats_and_runs_for_project(
    db: aiosqlite.Connection,
    job_id: str,
    *,
    allowed_projects: frozenset[str] | None,
    runs_limit: int = 10,
) -> tuple[dict[str, object], list[JobRun]]:
    cursor = await db.execute(
        f"SELECT {select_columns(JOB_COLUMNS)}, "
        "lifetime_run_count AS run_count, last_run_at "
        "FROM jobs WHERE job_id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    if row is None or (
        allowed_projects is not None and str(row["project"]) not in allowed_projects
    ):
        raise KeyError(f"Job not found: {job_id!r}")
    runs_cursor = await db.execute(
        f"SELECT {select_columns(JOB_RUN_COLUMNS)} FROM job_runs "
        "WHERE job_id = ? ORDER BY started_at DESC LIMIT ?",
        (job_id, runs_limit),
    )
    run_rows = cast(list[Mapping[str, object]], await runs_cursor.fetchall())
    return dict(row), [row_to_job_run(run_row) for run_row in run_rows]


async def build_job_with_stats_for_project(
    row: Mapping[str, object],
    runs: list[JobRun],
    *,
    redacted_cache_lookup: Callable[[str], str | None] | None = None,
    verified_cache: OrderedDict[str, tuple[str, str, str | None]] | None = None,
) -> tuple[Job, int, datetime | None, list[JobRun], str | None, str]:
    run_count = cast(int, row["run_count"])
    last_run_at = parse_dt(cast(str | None, row["last_run_at"]))
    job_id = cast(str, row["job_id"])
    stored = str(row["config_yaml"])

    keyring = EncryptionKeyring.from_settings(required=True)
    assert keyring is not None
    key_id = envelope_key_id(stored)
    ciphertext_sha256: str | None = None

    if verified_cache is not None:
        if key_id is None or key_id in keyring.keys:
            ciphertext_sha256 = await sha256_text_async(stored)
            entry = verified_cache.get(job_id)
            if (
                entry is not None
                and entry[0] == ciphertext_sha256
                and entry[2] == key_id
            ):
                verified_cache.move_to_end(job_id)
                verified_plaintext_sha256 = entry[1]
                if redacted_cache_lookup is not None:
                    cached_redacted = redacted_cache_lookup(verified_plaintext_sha256)
                    if cached_redacted is not None:
                        job = _row_to_job_without_decrypt(row, config_yaml="")
                        return (
                            job,
                            run_count,
                            last_run_at,
                            runs,
                            cached_redacted,
                            verified_plaintext_sha256,
                        )
            elif entry is not None:
                verified_cache.pop(job_id, None)
        else:
            verified_cache.pop(job_id, None)

    job = await row_to_job_async(row)
    actual_hash = await sha256_text_async(job.config_yaml)
    if verified_cache is not None:
        if ciphertext_sha256 is None:
            ciphertext_sha256 = await sha256_text_async(stored)
        verified_cache[job_id] = (ciphertext_sha256, actual_hash, key_id)
        verified_cache.move_to_end(job_id)
        while len(verified_cache) > VERIFIED_JOB_CONFIG_CACHE_ENTRIES:
            verified_cache.popitem(last=False)
    return job, run_count, last_run_at, runs, None, actual_hash


async def _get_job_metadata_in_db(
    db: aiosqlite.Connection,
    job_id: str,
) -> JobMetadata | None:
    cursor = await db.execute(
        f"SELECT {select_columns(JOB_METADATA_COLUMNS)} FROM jobs WHERE job_id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    return None if row is None else row_to_job_metadata(cast(Mapping[str, object], row))


async def _has_pending_webhooks(db: aiosqlite.Connection, job_id: str) -> bool:
    cursor = await db.execute(
        """SELECT 1 FROM webhook_deliveries
           WHERE job_id = ? AND status = 'pending'
           LIMIT 1""",
        (job_id,),
    )
    return await cursor.fetchone() is not None


async def _insert_job(
    db: aiosqlite.Connection,
    job: Job,
    *,
    prepared: tuple[str, str, str | None],
) -> None:
    current_trigger = job.current_trigger
    if current_trigger is None and job.current_run_id is not None:
        current_trigger = "scheduled" if job.schedule_cron is not None else "adhoc"
    needs_snapshot = job.status is JobStatus.queued and job.current_run_id is not None
    config_hash, protected_config, protected_snapshot = prepared
    try:
        await db.execute(
            """INSERT INTO jobs (job_id, project, name, status,
               config_yaml, config_hash, created_at, updated_at, schedule_cron,
               schedule_timezone, schedule_enabled, current_run_id, current_trigger,
               deletion_requested_at, delete_results_on_delete,
               schedule_failure_at, schedule_failure_code,
               schedule_consecutive_failures)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job.job_id,
                job.project,
                job.name,
                job.status.value,
                protected_config,
                config_hash,
                fmt_dt(job.created_at),
                fmt_dt(job.updated_at),
                job.schedule_cron,
                job.schedule_timezone,
                int(job.schedule_enabled),
                job.current_run_id,
                current_trigger,
                fmt_dt(job.deletion_requested_at),
                (
                    None
                    if job.delete_results_on_delete is None
                    else int(job.delete_results_on_delete)
                ),
                fmt_dt(job.schedule_failure_at),
                job.schedule_failure_code,
                job.schedule_consecutive_failures,
            ),
        )
    except aiosqlite.IntegrityError as exc:
        if is_duplicate_job_integrity_error(exc):
            raise DuplicateJobError(job.project, job.name) from exc
        raise
    if needs_snapshot and job.current_run_id is not None:
        await check_admission(db)
        assert protected_snapshot is not None
        trigger = current_trigger or "adhoc"
        queued_at = job.updated_at or job.created_at
        await db.execute(
            """INSERT INTO queued_run_snapshots
                   (run_id, job_id, trigger, config_hash, config_yaml, queued_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
            (
                job.current_run_id,
                job.job_id,
                trigger,
                config_hash,
                protected_snapshot,
                fmt_dt(queued_at),
            ),
        )


def _validate_scheduled_mutation(
    previous: Job | JobMetadata,
    *,
    expected_project: str | None = None,
    reject_active: bool = False,
    target_enabled: bool | None = None,
) -> ScheduledJobMutationOutcome | None:
    if previous.schedule_cron is None:
        action = ScheduledJobMutationAction.not_scheduled
    elif expected_project is not None and previous.project != expected_project:
        action = ScheduledJobMutationAction.project_conflict
    elif previous.status in {JobStatus.cancelled, JobStatus.deleting}:
        action = ScheduledJobMutationAction.lifecycle_conflict
    elif reject_active and (
        previous.status is JobStatus.running
        or (previous.status is JobStatus.queued and previous.current_run_id is not None)
    ):
        action = ScheduledJobMutationAction.active_conflict
    elif target_enabled is not None and previous.schedule_enabled is target_enabled:
        action = ScheduledJobMutationAction.unchanged
    else:
        return None
    return ScheduledJobMutationOutcome(action, previous, previous)


class _JobLifecycleMixin(_JobStoreBase):
    """CRUD, idempotency, scheduled-job management, cancellation, and deletion."""

    _verified_job_configs: OrderedDict[str, tuple[str, str, str | None]]

    @staticmethod
    async def _prepare_job_insert_crypto(job: Job) -> tuple[str, str, str | None]:
        snapshot_purpose = (
            f"queued_run_snapshots.config_yaml:{job.current_run_id}"
            if job.status is JobStatus.queued and job.current_run_id is not None
            else None
        )
        return await prepare_config_crypto_async(
            job.config_yaml,
            job_purpose=f"jobs.config_yaml:{job.job_id}",
            snapshot_purpose=snapshot_purpose,
        )

    # --- Core job CRUD & idempotency ---

    async def save_job(self, job: Job) -> str:
        prepared = await self._prepare_job_insert_crypto(job)
        async with self._write_tx(immediate=True) as db:
            await _insert_job(db, job, prepared=prepared)
        return job.job_id

    async def create_idempotent_job(
        self,
        job: Job,
        *,
        caller_scope: str,
        key_digest: str,
        request_hash: str,
        response_mode: str,
        expires_at: datetime,
    ) -> IdempotentJobOutcome:
        """Create one job/idempotency pair or return the serialized winner."""

        if job.current_run_id is None:
            raise ValueError("Idempotent ad-hoc jobs require current_run_id")
        prepared = await self._prepare_job_insert_crypto(job)
        existing_row: dict[str, object] | None = None
        async with self._write_tx(immediate=True) as db:
            await db.execute(
                """DELETE FROM scrape_idempotency
                   WHERE caller_scope = ? AND key_digest = ? AND expires_at <= ?""",
                (caller_scope, key_digest, fmt_dt(job.created_at)),
            )
            cursor = await db.execute(
                f"""SELECT scrape_idempotency.request_hash,
                           scrape_idempotency.run_id,
                           scrape_idempotency.response_mode,
                           {select_columns(JOB_COLUMNS, table_alias='jobs')}
                    FROM scrape_idempotency
                    JOIN jobs ON jobs.job_id = scrape_idempotency.job_id
                    WHERE scrape_idempotency.caller_scope = ?
                      AND scrape_idempotency.key_digest = ?""",
                (caller_scope, key_digest),
            )
            row = await cursor.fetchone()
            if row is not None:
                existing_row = dict(row)
            else:
                await _insert_job(db, job, prepared=prepared)
                await db.execute(
                    """INSERT INTO scrape_idempotency
                       (caller_scope, key_digest, request_hash, job_id, run_id,
                        response_mode, created_at, expires_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        caller_scope,
                        key_digest,
                        request_hash,
                        job.job_id,
                        job.current_run_id,
                        response_mode,
                        fmt_dt(job.created_at),
                        fmt_dt(expires_at),
                    ),
                )
        if existing_row is None:
            return IdempotentJobOutcome(
                action=IdempotentJobAction.created,
                job=job,
                run_id=job.current_run_id,
                response_mode=response_mode,
            )
        existing = await row_to_job_async(existing_row)
        action = (
            IdempotentJobAction.matched
            if (
                existing_row["request_hash"] == request_hash
                and existing_row["response_mode"] == response_mode
            )
            else IdempotentJobAction.conflict
        )
        return IdempotentJobOutcome(
            action=action,
            job=existing,
            run_id=cast(str, existing_row["run_id"]),
            response_mode=cast(str, existing_row["response_mode"]),
        )

    async def get_submission_receipt(
        self, caller_scope: str, key_digest: str, observed_at: datetime
    ) -> dict[str, object] | None:
        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT i.job_id, i.run_id, i.request_hash AS config_hash, j.project,
                          i.created_at, i.expires_at
                   FROM scrape_idempotency i JOIN jobs j ON j.job_id = i.job_id
                   WHERE i.caller_scope = ? AND i.key_digest = ? AND i.expires_at > ?""",
                (caller_scope, key_digest, fmt_dt(observed_at)),
            )
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def delete_expired_idempotency_records(
        self, expired_before: datetime, *, limit: int
    ) -> int:
        if limit < 1:
            raise ValueError("Idempotency cleanup limit must be positive")
        async with self._write_tx() as db:
            cursor = await db.execute(
                """DELETE FROM scrape_idempotency
                   WHERE rowid IN (
                       SELECT rowid FROM scrape_idempotency
                       WHERE expires_at <= ?
                       ORDER BY expires_at, caller_scope, key_digest
                       LIMIT ?
                   )""",
                (fmt_dt(expired_before), limit),
            )
            return cursor.rowcount

    async def get_job(self, job_id: str) -> Job:
        async with self._read_db() as db:
            cursor = await db.execute(
                f"SELECT {select_columns(JOB_COLUMNS)} FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            raw = None if row is None else dict(row)
        if raw is None:
            raise KeyError(f"Job not found: {job_id!r}")
        return await row_to_job_async(raw)

    async def get_job_metadata(self, job_id: str) -> JobMetadata:
        async with self._read_db() as db:
            metadata = await _get_job_metadata_in_db(db, job_id)
        if metadata is None:
            raise KeyError(f"Job not found: {job_id!r}")
        return metadata

    async def get_job_project(self, job_id: str) -> str:
        async with self._read_db() as db:
            cursor = await db.execute("SELECT project FROM jobs WHERE job_id = ?", (job_id,))
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(f"Job not found: {job_id!r}")
        return cast(str, row["project"])

    async def get_job_with_stats(self, job_id: str) -> tuple[Job, int, datetime | None]:
        async with self._read_db() as db:
            cursor = await db.execute(
                f"SELECT {select_columns(JOB_COLUMNS)}, "
                "lifetime_run_count AS run_count, last_run_at "
                "FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            raw = None if row is None else dict(row)
        if raw is None:
            raise KeyError(f"Job not found: {job_id!r}")
        return await row_to_job_with_stats_async(raw)

    async def get_job_with_stats_for_project(
        self,
        job_id: str,
        *,
        allowed_projects: frozenset[str] | None,
        runs_limit: int = 10,
        redacted_cache_lookup: Callable[[str], str | None] | None = None,
    ) -> tuple[Job, int, datetime | None, list[JobRun], str | None, str]:
        async with self._read_db() as db:
            row, runs = await fetch_job_with_stats_and_runs_for_project(
                db, job_id, allowed_projects=allowed_projects, runs_limit=runs_limit
            )
        return await build_job_with_stats_for_project(
            row,
            runs,
            redacted_cache_lookup=redacted_cache_lookup,
            verified_cache=self._verified_job_configs,
        )

    async def list_active_run_identities(self) -> set[tuple[str, str, str]]:
        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT project, name, current_run_id
                   FROM jobs
                   WHERE status IN ('queued', 'running')
                     AND current_run_id IS NOT NULL"""
            )
            rows = await cursor.fetchall()
        return {
            (str(row["project"]), str(row["name"]), str(row["current_run_id"]))
            for row in rows
        }

    async def list_jobs_with_stats(
        self, project: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[tuple[JobSummary, int, datetime | None]]:
        sql, params = build_list_jobs_with_stats_query(project, limit, offset)
        async with self._read_db() as db:
            cursor = await db.execute(sql, params)
            rows = cast(list[Mapping[str, object]], await cursor.fetchall())
        return [row_to_job_summary_with_stats(row) for row in rows]

    async def summary_by_project(self) -> list[tuple[str, str, int]]:
        async with self._read_db() as db:
            cursor = await db.execute(PROJECT_SUMMARY_QUERY)
            rows = cast(list[Mapping[str, object]], await cursor.fetchall())
        return [row_to_project_summary(row) for row in rows]

    # --- Scheduled jobs ---

    async def update_scheduled_job(
        self,
        job_id: str,
        *,
        project: str,
        name: str,
        config_yaml: str,
        schedule_cron: str,
        schedule_timezone: str,
        schedule_enabled: bool,
        updated_at: datetime,
    ) -> ScheduledJobMutationOutcome:
        """Replace future scheduled config while excluding an accepted run."""

        config_hash, protected_config, _ = await prepare_config_crypto_async(
            config_yaml, job_purpose=f"jobs.config_yaml:{job_id}"
        )
        async with self._write_tx(immediate=True) as db:
            previous = await _get_job_in_db(db, job_id)
            if previous is None:
                return ScheduledJobMutationOutcome(ScheduledJobMutationAction.missing)
            rejected = _validate_scheduled_mutation(
                previous, expected_project=project, reject_active=True
            )
            if rejected is not None:
                return rejected
            try:
                await db.execute(
                    """UPDATE jobs
                       SET project = ?, name = ?, config_yaml = ?, config_hash = ?,
                           schedule_cron = ?, schedule_timezone = ?,
                           schedule_enabled = ?, updated_at = ?
                       WHERE job_id = ?""",
                    (
                        project,
                        name,
                        protected_config,
                        config_hash,
                        schedule_cron,
                        schedule_timezone,
                        int(schedule_enabled),
                        fmt_dt(updated_at),
                        job_id,
                    ),
                )
            except aiosqlite.IntegrityError as exc:
                if is_duplicate_job_integrity_error(exc):
                    raise DuplicateJobError(project, name) from exc
                raise
            current = previous.model_copy(
                update={
                    "project": project,
                    "name": name,
                    "config_yaml": config_yaml,
                    "schedule_cron": schedule_cron,
                    "schedule_timezone": schedule_timezone,
                    "schedule_enabled": schedule_enabled,
                    "updated_at": updated_at,
                }
            )
            return ScheduledJobMutationOutcome(
                ScheduledJobMutationAction.updated, previous, current
            )

    async def set_schedule_enabled(
        self, job_id: str, *, enabled: bool, updated_at: datetime
    ) -> ScheduledJobMutationOutcome:
        """Persist pause/resume state independently of current run execution."""

        async with self._write_tx(immediate=True) as db:
            previous = await _get_job_metadata_in_db(db, job_id)
            if previous is None:
                return ScheduledJobMutationOutcome(ScheduledJobMutationAction.missing)
            rejected = _validate_scheduled_mutation(previous, target_enabled=enabled)
            if rejected is not None:
                return rejected
            await db.execute(
                """UPDATE jobs SET schedule_enabled = ?, updated_at = ?
                   WHERE job_id = ?""",
                (int(enabled), fmt_dt(updated_at), job_id),
            )
            current = previous.model_copy(
                update={"schedule_enabled": enabled, "updated_at": updated_at}
            )
            return ScheduledJobMutationOutcome(
                ScheduledJobMutationAction.updated, previous, current
            )

    async def restore_scheduled_job(
        self, expected: Job | JobMetadata, previous: Job | JobMetadata
    ) -> bool:
        """Restore one exact just-written snapshot after local scheduler failure."""

        expected_hash = (
            expected.config_hash
            if isinstance(expected, JobMetadata)
            else sha256_text(expected.config_yaml)
        )
        set_config = ""
        set_params: tuple[object, ...] = ()
        if not isinstance(previous, JobMetadata):
            previous_hash, previous_ciphertext, _ = await prepare_config_crypto_async(
                previous.config_yaml, job_purpose=f"jobs.config_yaml:{previous.job_id}"
            )
            set_config = "config_yaml = ?, config_hash = ?, "
            set_params = (previous_ciphertext, previous_hash)
        async with self._write_tx() as db:
            cursor = await db.execute(
                f"""UPDATE jobs
                    SET project = ?, name = ?, {set_config}schedule_cron = ?,
                        schedule_timezone = ?, schedule_enabled = ?, updated_at = ?
                    WHERE job_id = ?
                      AND project = ? AND name = ? AND config_hash = ?
                      AND schedule_cron IS ? AND schedule_timezone = ?
                      AND schedule_enabled = ? AND updated_at IS ?
                      AND status = ? AND current_run_id IS ?""",
                (
                    previous.project,
                    previous.name,
                    *set_params,
                    previous.schedule_cron,
                    previous.schedule_timezone,
                    int(previous.schedule_enabled),
                    fmt_dt(previous.updated_at),
                    expected.job_id,
                    expected.project,
                    expected.name,
                    expected_hash,
                    expected.schedule_cron,
                    expected.schedule_timezone,
                    int(expected.schedule_enabled),
                    fmt_dt(expected.updated_at),
                    expected.status.value,
                    expected.current_run_id,
                ),
            )
            return cursor.rowcount == 1

    async def rollback_scheduled_job_creation(self, job_id: str) -> bool:
        """Remove a scheduled row only before any run or delivery exists."""

        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """DELETE FROM jobs
                   WHERE job_id = ?
                     AND schedule_cron IS NOT NULL
                     AND status = 'queued'
                     AND current_run_id IS NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM job_runs WHERE job_runs.job_id = jobs.job_id
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM webhook_deliveries
                         WHERE webhook_deliveries.job_id = jobs.job_id
                     )""",
                (job_id,),
            )
            return cursor.rowcount == 1

    async def record_scheduled_trigger_failure(
        self, job_id: str, run_id: str, *, failed_at: datetime, failure_code: str
    ) -> bool:
        """Persist one sanitized missed fire and the schedule's degraded state."""

        if _SCHEDULE_FAILURE_CODE_RE.fullmatch(failure_code) is None:
            raise ValueError("Scheduled failure code must be a bounded safe identifier")
        failed_text = fmt_dt(failed_at)
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """SELECT config_hash, status, current_run_id
                   FROM jobs
                   WHERE job_id = ?
                     AND schedule_cron IS NOT NULL
                     AND schedule_enabled = 1
                     AND status NOT IN ('cancelled', 'deleting')""",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return False
            cursor = await db.execute(
                """INSERT OR IGNORE INTO job_runs
                       (run_id, job_id, status, trigger, config_hash, config_yaml,
                        started_at, heartbeat_at, completed_at, record_count,
                        error_count, webhook_reconciled_at, failure_code)
                       VALUES (?, ?, 'failed', 'scheduled', ?, NULL, ?, ?, ?, 0, 1, ?, ?)""",
                (
                    run_id,
                    job_id,
                    cast(str, row["config_hash"]),
                    failed_text,
                    failed_text,
                    failed_text,
                    failed_text,
                    failure_code,
                ),
            )
            if cursor.rowcount == 0:
                existing = await (
                    await db.execute(
                        "SELECT status FROM job_runs WHERE job_id = ? AND run_id = ?",
                        (job_id, run_id),
                    )
                ).fetchone()
                if existing is None or existing["status"] != JobStatus.failed.value:
                    await db.rollback()
                    return False

            parent_can_converge = (
                row["status"]
                not in {
                    JobStatus.queued.value,
                    JobStatus.running.value,
                    JobStatus.cancelled.value,
                    JobStatus.deleting.value,
                }
                or (
                    row["status"] == JobStatus.queued.value
                    and row["current_run_id"] in {None, run_id}
                )
            )
            await db.execute(
                """UPDATE jobs
                   SET schedule_failure_at = ?,
                       schedule_failure_code = ?,
                       schedule_consecutive_failures = schedule_consecutive_failures + 1,
                       status = CASE WHEN ? THEN 'failed' ELSE status END,
                       current_run_id = CASE WHEN ? THEN ? ELSE current_run_id END,
                       current_trigger = CASE WHEN ? THEN 'scheduled' ELSE current_trigger END,
                       updated_at = CASE WHEN ? THEN ? ELSE updated_at END
                   WHERE job_id = ?""",
                (
                    failed_text,
                    failure_code,
                    int(parent_can_converge),
                    int(parent_can_converge),
                    run_id,
                    int(parent_can_converge),
                    int(parent_can_converge),
                    failed_text,
                    job_id,
                ),
            )
            return True

    async def clear_scheduled_trigger_failure(self, job_id: str) -> bool:
        """Clear degraded schedule state after a fire is accepted by Redis."""

        async with self._write_tx() as db:
            cursor = await db.execute(
                """UPDATE jobs
                   SET schedule_failure_at = NULL,
                       schedule_failure_code = NULL,
                       schedule_consecutive_failures = 0
                   WHERE job_id = ?
                     AND schedule_cron IS NOT NULL
                     AND schedule_failure_at IS NOT NULL""",
                (job_id,),
            )
            return cursor.rowcount == 1

    async def list_scheduled_trigger_failures(self) -> list[tuple[str, str]]:
        """Return unresolved failures for enabled, locally runnable schedules."""

        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT job_id, schedule_failure_code
                   FROM jobs
                   WHERE schedule_cron IS NOT NULL
                     AND schedule_enabled = 1
                     AND status NOT IN ('cancelled', 'deleting')
                     AND schedule_failure_at IS NOT NULL
                     AND schedule_failure_code IS NOT NULL
                   ORDER BY schedule_failure_at, job_id"""
            )
            rows = await cursor.fetchall()
        return [(str(row["job_id"]), str(row["schedule_failure_code"])) for row in rows]

    async def list_scheduled_jobs(self) -> list[tuple[str, str, str, bool]]:
        """Return ID, cron, timezone, and enabled state for scheduled jobs."""

        async with self._read_db() as db:
            cursor = await db.execute(SCHEDULED_JOBS_QUERY)
            rows = cast(list[Mapping[str, object]], await cursor.fetchall())
        return [row_to_schedule_state(row) for row in rows]

    # --- Cancellation & deletion ---

    async def cancel_job(
        self, job_id: str, cancelled_at: datetime, *, expected_run_id: str | None = None
    ) -> CancellationOutcome:
        cancelled_text = fmt_dt(cancelled_at)
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                "SELECT status, current_run_id FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return CancellationOutcome(CancellationAction.missing, job_id, None, None, None)

            prior_status = JobStatus(str(row["status"]))
            run_id = cast(str | None, row["current_run_id"])
            if expected_run_id is not None and run_id != expected_run_id:
                await db.rollback()
                return CancellationOutcome(
                    CancellationAction.run_conflict, job_id, run_id, prior_status, prior_status
                )
            if prior_status is JobStatus.cancelled:
                await db.rollback()
                return CancellationOutcome(
                    CancellationAction.already_cancelled,
                    job_id,
                    run_id,
                    prior_status,
                    JobStatus.cancelled,
                )
            if prior_status not in {JobStatus.queued, JobStatus.running}:
                await db.rollback()
                return CancellationOutcome(
                    CancellationAction.conflict, job_id, run_id, prior_status, prior_status
                )

            if prior_status is JobStatus.running:
                if run_id is None:
                    raise RuntimeError("Running job cannot be cancelled without current_run_id")
                cursor = await db.execute(
                    """UPDATE job_runs
                       SET status = 'cancelled', completed_at = ?
                       WHERE job_id = ?
                         AND run_id = ?
                         AND status = 'running'""",
                    (cancelled_text, job_id, run_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Running job cancellation could not update its exact run")
            # Keep an unstarted delivery's immutable snapshot for exact-run recovery.
            # Job deletion/retention cascades it; it does not become a fake execution.

            cursor = await db.execute(
                """UPDATE jobs
                   SET status = 'cancelled',
                       schedule_enabled = 0,
                       updated_at = ?
                   WHERE job_id = ?
                     AND status = ?
                     AND current_run_id IS ?""",
                (cancelled_text, job_id, prior_status.value, run_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Job cancellation lost ownership inside its transaction")
            return CancellationOutcome(
                CancellationAction.cancelled,
                job_id,
                run_id,
                prior_status,
                JobStatus.cancelled,
            )

    async def reserve_job_deletion(
        self, job_id: str, *, delete_results: bool, requested_at: datetime
    ) -> DeletionReservationOutcome:
        requested_text = fmt_dt(requested_at)
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """SELECT status, current_run_id, delete_results_on_delete
                   FROM jobs WHERE job_id = ?""",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return DeletionReservationOutcome(
                    DeletionReservationAction.missing, job_id, None, None, delete_results
                )

            prior_status = JobStatus(str(row["status"]))
            run_id = cast(str | None, row["current_run_id"])
            stored_policy = row["delete_results_on_delete"]
            if prior_status in {JobStatus.queued, JobStatus.running}:
                await db.rollback()
                return DeletionReservationOutcome(
                    DeletionReservationAction.active_conflict,
                    job_id,
                    run_id,
                    prior_status,
                    delete_results,
                )
            if prior_status is JobStatus.deleting:
                if stored_policy is None or bool(stored_policy) != delete_results:
                    await db.rollback()
                    return DeletionReservationOutcome(
                        DeletionReservationAction.policy_conflict,
                        job_id,
                        run_id,
                        prior_status,
                        delete_results,
                    )
                action = DeletionReservationAction.resumed
            elif prior_status in {
                JobStatus.cancelled,
                JobStatus.complete,
                JobStatus.partial,
                JobStatus.failed,
            }:
                action = DeletionReservationAction.created
            else:  # pragma: no cover - exhaustive enum defense
                raise RuntimeError(f"Unsupported deletion source status: {prior_status.value}")

            if await _has_pending_webhooks(db, job_id):
                await db.rollback()
                return DeletionReservationOutcome(
                    DeletionReservationAction.pending_webhook_conflict,
                    job_id,
                    run_id,
                    prior_status,
                    delete_results,
                )

            if action is DeletionReservationAction.created:
                cursor = await db.execute(
                    """UPDATE jobs
                       SET status = 'deleting',
                           schedule_enabled = 0,
                           updated_at = ?,
                           deletion_requested_at = ?,
                           delete_results_on_delete = ?
                       WHERE job_id = ?
                         AND status = ?
                         AND current_run_id IS ?""",
                    (
                        requested_text,
                        requested_text,
                        int(delete_results),
                        job_id,
                        prior_status.value,
                        run_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Deletion reservation lost ownership inside transaction")
            cursor = await db.execute(
                "SELECT run_id FROM job_runs WHERE job_id = ? ORDER BY run_id",
                (job_id,),
            )
            owned_run_ids = {str(item["run_id"]) for item in await cursor.fetchall()}
            if run_id is not None:
                owned_run_ids.add(run_id)
            return DeletionReservationOutcome(
                action,
                job_id,
                run_id,
                prior_status,
                delete_results,
                tuple(sorted(owned_run_ids)),
            )

    async def finalize_job_deletion(
        self,
        job_id: str,
        *,
        delete_results: bool,
        preserve_idempotency_after: datetime | None = None,
    ) -> DeletionFinalizationOutcome:
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                "SELECT status, delete_results_on_delete FROM jobs WHERE job_id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return DeletionFinalizationOutcome(DeletionFinalizationAction.missing, job_id)
            if row["status"] != JobStatus.deleting.value:
                await db.rollback()
                return DeletionFinalizationOutcome(DeletionFinalizationAction.not_reserved, job_id)
            if (
                row["delete_results_on_delete"] is None
                or bool(row["delete_results_on_delete"]) != delete_results
            ):
                await db.rollback()
                return DeletionFinalizationOutcome(
                    DeletionFinalizationAction.policy_conflict, job_id
                )
            if await _has_pending_webhooks(db, job_id):
                await db.rollback()
                return DeletionFinalizationOutcome(
                    DeletionFinalizationAction.pending_webhook_conflict, job_id
                )
            if preserve_idempotency_after is not None:
                cursor = await db.execute(
                    """SELECT 1 FROM scrape_idempotency
                       WHERE job_id = ? AND expires_at > ?
                       LIMIT 1""",
                    (job_id, fmt_dt(preserve_idempotency_after)),
                )
                if await cursor.fetchone() is not None:
                    await db.rollback()
                    return DeletionFinalizationOutcome(
                        DeletionFinalizationAction.unexpired_idempotency_conflict, job_id
                    )

            await db.execute("DELETE FROM webhook_deliveries WHERE job_id = ?", (job_id,))
            await db.execute("DELETE FROM scrape_idempotency WHERE job_id = ?", (job_id,))
            await db.execute("DELETE FROM queued_run_snapshots WHERE job_id = ?", (job_id,))
            await db.execute("DELETE FROM job_runs WHERE job_id = ?", (job_id,))
            cursor = await db.execute(
                """DELETE FROM jobs
                   WHERE job_id = ?
                     AND status = 'deleting'
                     AND delete_results_on_delete = ?""",
                (job_id, int(delete_results)),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Final job deletion lost its persisted reservation")
            return DeletionFinalizationOutcome(DeletionFinalizationAction.deleted, job_id)
