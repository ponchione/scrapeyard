"""Run lifecycle and ownership mixin for jobs.db."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import cast

import aiosqlite

from scrapeyard.common.dt import fmt_dt
from scrapeyard.models.job import JobRun, JobStatus
from scrapeyard.storage.job_lifecycle import (
    _OFFLOAD_CRYPTO_THRESHOLD_CHARS,
    check_admission,
    prepare_config_crypto_async,
    sha256_text_async,
)
from scrapeyard.storage.job_maintenance import (
    TERMINAL_RUN_STATUSES,
    commit_terminal_intent,
    validate_terminal_delivery,
)
from scrapeyard.storage.job_recovery import (
    fail_queued_job_and_record,
    insert_failed_queued_run,
)
from scrapeyard.storage.job_rows import (
    JOB_RUN_COLUMNS,
    _JobStoreBase,
    row_to_job_run,
    select_columns,
)
from scrapeyard.storage.secret_envelope import protect_text
from scrapeyard.storage.types import RunOwnershipError
from scrapeyard.storage.webhook_outbox import WebhookDeliveryCreate

_RUN_IDENTITY_CACHE_ENTRIES = 256


class RunStateCache:
    """Bounded LRU verification cache for exact run identity reads."""

    def __init__(self, *, max_entries: int = _RUN_IDENTITY_CACHE_ENTRIES) -> None:
        self._max_entries = max_entries
        self._run_identities: OrderedDict[str, tuple[object, object]] = OrderedDict()
        self._verified_runs: OrderedDict[
            tuple[str, str], tuple[str, str, str, object, object]
        ] = OrderedDict()

    async def resolve_state(
        self,
        row: Mapping[str, object] | None,
        *,
        job_id: str,
        run_id: str,
        reveal_identity: Callable[..., tuple[object, object] | None],
    ) -> dict[str, object] | None:
        if row is None or row["config_yaml"] is None:
            return None
        state = dict(row)
        config_hash = cast(str, state["config_hash"])
        origin = str(state.pop("origin"))
        encrypted_config = str(state.pop("config_yaml"))
        ciphertext_digest = await sha256_text_async(encrypted_config)
        run_key = (job_id, run_id)
        cached_run = self._verified_runs.get(run_key)
        if cached_run is not None and cached_run[:3] == (origin, config_hash, ciphertext_digest):
            project, name = cached_run[3], cached_run[4]
            if project != state["project"] or not isinstance(name, str):
                raise ValueError("Exact run configuration identity mismatch")
            self._verified_runs.move_to_end(run_key)
            state["name"] = name
            return state
        cached_identity = self._run_identities.get(config_hash)
        purpose = f"{origin}.config_yaml:{run_id}"
        if cached_identity is None or len(encrypted_config) >= _OFFLOAD_CRYPTO_THRESHOLD_CHARS:
            identity = await asyncio.to_thread(
                reveal_identity,
                encrypted_config,
                purpose=purpose,
                expected_hash=config_hash,
                cached_identity=cached_identity,
            )
        else:
            identity = reveal_identity(
                encrypted_config,
                purpose=purpose,
                expected_hash=config_hash,
                cached_identity=cached_identity,
            )
        if identity is None:
            raise ValueError("Exact run configuration hash mismatch")
        if cached_identity is None:
            self._run_identities[config_hash] = identity
            if len(self._run_identities) > self._max_entries:
                self._run_identities.popitem(last=False)
        else:
            self._run_identities.move_to_end(config_hash)
        project, name = identity
        if project != state["project"] or not isinstance(name, str):
            raise ValueError("Exact run configuration identity mismatch")
        self._verified_runs[run_key] = (origin, config_hash, ciphertext_digest, project, name)
        if len(self._verified_runs) > self._max_entries:
            self._verified_runs.popitem(last=False)
        state["name"] = name
        return state


def _resolve_queued_config_source(
    row: Mapping[str, object],
    *,
    job_id: str,
    run_id: str,
) -> tuple[str, str, str, bool]:
    """Return ``(ciphertext, config_hash, purpose, from_snapshot)`` from a joined row."""

    snapshot_yaml = cast(str | None, row["snapshot_config_yaml"])
    if snapshot_yaml is not None:
        return (
            snapshot_yaml,
            cast(str, row["snapshot_config_hash"]),
            f"queued_run_snapshots.config_yaml:{run_id}",
            True,
        )
    # Upgrade compatibility for deliveries accepted before migration 019.
    return (
        cast(str, row["parent_config_yaml"]),
        cast(str, row["parent_config_hash"]),
        f"jobs.config_yaml:{job_id}",
        False,
    )


async def _transition_running_run_terminal(
    db: aiosqlite.Connection,
    *,
    operation: str,
    job_id: str,
    run_id: str,
    status: str,
    completed_at: datetime,
    record_count: int | None,
    error_count: int,
    heartbeat_cutoff: datetime | None,
    webhook_delivery: WebhookDeliveryCreate | None,
    checkpoint: str | None = None,
) -> None:
    """Atomically finalize or fail a running run, its parent, and optional intent."""

    completed_text = fmt_dt(completed_at)
    params: list[object] = [status, completed_text]
    if record_count is not None:
        record_clause = "record_count = ?"
        params.append(record_count)
    else:
        record_clause = "record_count = COALESCE(record_count, 0)"
    params.extend([error_count, completed_text, job_id, run_id])
    heartbeat_clause = ""
    if heartbeat_cutoff is not None:
        heartbeat_clause = " AND heartbeat_at > ?"
        params.append(fmt_dt(heartbeat_cutoff))

    cursor = await db.execute(
        f"""UPDATE job_runs
            SET status = ?, completed_at = ?,
                {record_clause}, error_count = ?,
                webhook_reconciled_at = ?
            WHERE job_id = ?
              AND run_id = ?
              AND status = 'running'{heartbeat_clause}""",
        params,
    )
    if cursor.rowcount != 1:
        raise RunOwnershipError(operation, job_id, run_id)
    cursor = await db.execute(
        """UPDATE jobs
           SET status = ?, updated_at = ?
           WHERE job_id = ?
             AND status = 'running'
             AND current_run_id = ?""",
        (status, completed_text, job_id, run_id),
    )
    if cursor.rowcount != 1:
        raise RunOwnershipError(operation, job_id, run_id)
    await commit_terminal_intent(
        db,
        webhook_delivery,
        job_id=job_id,
        run_id=run_id,
        status=status,
        created_at=completed_at,
        checkpoint=checkpoint,
    )


class _JobRunsMixin(_JobStoreBase):
    """Run lifecycle, ownership, and exact-run-state methods on SQLiteJobStore."""

    _run_state_cache: RunStateCache

    async def run_is_active(self, job_id: str, run_id: str) -> bool:
        """Check exact parent/run ownership at a cooperative lifecycle boundary."""

        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT 1
                   FROM jobs
                   JOIN job_runs
                     ON job_runs.job_id = jobs.job_id
                    AND job_runs.run_id = jobs.current_run_id
                   WHERE jobs.job_id = ?
                     AND jobs.current_run_id = ?
                     AND jobs.status = 'running'
                     AND job_runs.status = 'running'""",
                (job_id, run_id),
            )
            return await cursor.fetchone() is not None

    async def result_run_is_active(
        self,
        project: str,
        job_name: str,
        run_id: str,
    ) -> bool:
        """Protect exact queued/running result ownership during reconciliation."""

        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT 1
                   FROM jobs
                   WHERE project = ?
                     AND name = ?
                     AND current_run_id = ?
                     AND status IN ('queued', 'running')
                   LIMIT 1""",
                (project, job_name, run_id),
            )
            return await cursor.fetchone() is not None

    async def get_job_runs(self, job_id: str, limit: int = 10) -> list[JobRun]:
        """Return the last N runs for a job, newest first."""

        async with self._read_db() as db:
            cursor = await db.execute(
                f"SELECT {select_columns(JOB_RUN_COLUMNS)} FROM job_runs WHERE job_id = ? "
                "ORDER BY started_at DESC LIMIT ?",
                (job_id, limit),
            )
            rows = cast(list[Mapping[str, object]], await cursor.fetchall())
        return [row_to_job_run(row) for row in rows]

    async def get_job_run(self, job_id: str, run_id: str) -> JobRun | None:
        """Return one run only when it belongs to the expected parent job."""

        async with self._read_db() as db:
            cursor = await db.execute(
                f"SELECT {select_columns(JOB_RUN_COLUMNS)} FROM job_runs "
                "WHERE job_id = ? AND run_id = ?",
                (job_id, run_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return row_to_job_run(cast(Mapping[str, object], row))

    async def get_job_run_state(self, job_id: str, run_id: str) -> dict[str, object] | None:
        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT j.job_id, j.project, j.name,
                          COALESCE(r.run_id, q.run_id) AS run_id,
                          CASE WHEN r.config_yaml IS NOT NULL THEN r.config_hash
                               ELSE COALESCE(q.config_hash, r.config_hash) END AS config_hash,
                          COALESCE(r.status, j.status) AS status,
                          r.started_at, r.completed_at, r.failure_code,
                          COALESCE(r.config_yaml, q.config_yaml) AS config_yaml,
                          CASE WHEN r.config_yaml IS NOT NULL
                               THEN 'job_runs' ELSE 'queued_run_snapshots' END AS origin
                   FROM jobs j
                   LEFT JOIN job_runs r ON r.job_id = j.job_id AND r.run_id = ?
                   LEFT JOIN queued_run_snapshots q
                     ON q.job_id = j.job_id AND q.run_id = ? AND q.run_id = j.current_run_id
                   WHERE j.job_id = ?
                     AND (
                         r.run_id IS NOT NULL
                         OR (q.run_id IS NOT NULL AND j.status IN ('queued', 'cancelled'))
                     )""",
                (run_id, run_id, job_id),
            )
            fetched = await cursor.fetchone()
            row = None if fetched is None else dict(fetched)
        return await self._run_state_cache.resolve_state(
            row, job_id=job_id, run_id=run_id, reveal_identity=self._reveal_verified_identity
        )

    async def get_job_run_state_for_project(
        self, job_id: str, run_id: str, *, allowed_projects: frozenset[str] | None
    ) -> tuple[bool, dict[str, object] | None]:
        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT j.job_id, j.project, j.name,
                          COALESCE(r.run_id, q.run_id) AS run_id,
                          CASE WHEN r.config_yaml IS NOT NULL THEN r.config_hash
                               ELSE COALESCE(q.config_hash, r.config_hash) END AS config_hash,
                          COALESCE(r.status, j.status) AS status,
                          r.started_at, r.completed_at, r.failure_code,
                          COALESCE(r.config_yaml, q.config_yaml) AS config_yaml,
                          CASE WHEN r.config_yaml IS NOT NULL
                               THEN 'job_runs' ELSE 'queued_run_snapshots' END AS origin,
                          CASE
                              WHEN r.run_id IS NOT NULL
                                OR (q.run_id IS NOT NULL AND j.status IN ('queued', 'cancelled'))
                              THEN 1 ELSE 0
                          END AS has_run
                   FROM jobs j
                   LEFT JOIN job_runs r ON r.job_id = j.job_id AND r.run_id = ?
                   LEFT JOIN queued_run_snapshots q
                     ON q.job_id = j.job_id AND q.run_id = ? AND q.run_id = j.current_run_id
                   WHERE j.job_id = ?""",
                (run_id, run_id, job_id),
            )
            fetched = await cursor.fetchone()
            row = None if fetched is None else dict(fetched)
        if row is None:
            return False, None
        if allowed_projects is not None and str(row["project"]) not in allowed_projects:
            return False, None
        if not row["has_run"]:
            return True, None
        state_row = dict(row)
        state_row.pop("has_run", None)
        state = await self._run_state_cache.resolve_state(
            state_row,
            job_id=job_id,
            run_id=run_id,
            reveal_identity=self._reveal_verified_identity,
        )
        return True, state

    async def get_queued_run_config(self, job_id: str, run_id: str) -> str:
        """Load the encrypted immutable config for one accepted delivery."""

        async with self._read_db() as db:
            cursor = await db.execute(
                """SELECT queued_run_snapshots.config_yaml AS snapshot_config_yaml,
                          queued_run_snapshots.config_hash AS snapshot_config_hash,
                          jobs.config_yaml AS parent_config_yaml,
                          jobs.config_hash AS parent_config_hash
                   FROM jobs
                   LEFT JOIN queued_run_snapshots
                     ON queued_run_snapshots.job_id = jobs.job_id
                    AND queued_run_snapshots.run_id = jobs.current_run_id
                   WHERE jobs.job_id = ?
                     AND jobs.status = 'queued'
                     AND jobs.current_run_id = ?""",
                (job_id, run_id),
            )
            row = await cursor.fetchone()
            mapped = None if row is None else dict(row)
        if mapped is None:
            raise RunOwnershipError("load queued config", job_id, run_id)
        raw_config, expected_hash, purpose, from_snapshot = _resolve_queued_config_source(
            mapped, job_id=job_id, run_id=run_id
        )
        if len(raw_config) >= _OFFLOAD_CRYPTO_THRESHOLD_CHARS:
            config_yaml = await asyncio.to_thread(
                self._reveal_verified,
                raw_config,
                purpose=purpose,
                expected_hash=expected_hash,
            )
        else:
            config_yaml = self._reveal_verified(
                raw_config, purpose=purpose, expected_hash=expected_hash
            )
        if config_yaml is None:
            label = "Queued run" if from_snapshot else "Legacy queued"
            raise ValueError(f"{label} configuration hash mismatch")
        return config_yaml

    def _reencrypt_claimed_config(
        self,
        ciphertext: str,
        *,
        purpose: str,
        config_hash: str,
        run_id: str,
    ) -> str | None:
        config_yaml = self._reveal_verified(
            ciphertext,
            purpose=purpose,
            expected_hash=config_hash,
        )
        if config_yaml is None:
            return None
        return protect_text(
            config_yaml,
            purpose=f"job_runs.config_yaml:{run_id}",
        )

    async def claim_run(
        self, run_id: str, job_id: str, trigger: str, config_hash: str, started_at: datetime
    ) -> bool:
        """Atomically transition one queued delivery to an owned running run."""

        async with self._read_db() as db:
            preread_cursor = await db.execute(
                """SELECT queued_run_snapshots.config_yaml AS snapshot_config_yaml,
                          queued_run_snapshots.config_hash AS snapshot_config_hash,
                          queued_run_snapshots.trigger AS snapshot_trigger,
                          jobs.config_yaml AS parent_config_yaml,
                          jobs.config_hash AS parent_config_hash
                   FROM jobs
                   LEFT JOIN queued_run_snapshots
                     ON queued_run_snapshots.job_id = jobs.job_id
                    AND queued_run_snapshots.run_id = ?
                   WHERE jobs.job_id = ?
                     AND jobs.status = 'queued'
                     AND jobs.current_run_id IS ?
                     AND (jobs.current_trigger = ? OR jobs.current_trigger IS NULL)""",
                (run_id, job_id, run_id, trigger),
            )
            preread_row = await preread_cursor.fetchone()
            preread_map = None if preread_row is None else dict(preread_row)

        prepared_config: tuple[bool, str, str | None] | None = None
        if preread_map is not None:
            pre_raw, pre_hash, pre_purpose, pre_snap = _resolve_queued_config_source(
                preread_map, job_id=job_id, run_id=run_id
            )
            if (not pre_snap or preread_map["snapshot_trigger"] == trigger) and (
                pre_hash == config_hash
            ):
                if len(pre_raw) >= _OFFLOAD_CRYPTO_THRESHOLD_CHARS:
                    reencrypted = await asyncio.to_thread(
                        self._reencrypt_claimed_config,
                        pre_raw,
                        purpose=pre_purpose,
                        config_hash=config_hash,
                        run_id=run_id,
                    )
                else:
                    reencrypted = self._reencrypt_claimed_config(
                        pre_raw,
                        purpose=pre_purpose,
                        config_hash=config_hash,
                        run_id=run_id,
                    )
                prepared_config = (pre_snap, pre_raw, reencrypted)

        timestamp = fmt_dt(started_at)
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """UPDATE jobs
                   SET status = 'running', updated_at = ?, current_trigger = ?
                   WHERE job_id = ?
                     AND status = 'queued'
                     AND current_run_id IS ?
                     AND (current_trigger = ? OR current_trigger IS NULL)""",
                (timestamp, trigger, job_id, run_id, trigger),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            cursor = await db.execute(
                """SELECT queued_run_snapshots.config_yaml AS snapshot_config_yaml,
                          queued_run_snapshots.config_hash AS snapshot_config_hash,
                          queued_run_snapshots.trigger AS snapshot_trigger,
                          jobs.config_yaml AS parent_config_yaml,
                          jobs.config_hash AS parent_config_hash
                   FROM jobs
                   LEFT JOIN queued_run_snapshots
                     ON queued_run_snapshots.job_id = jobs.job_id
                    AND queued_run_snapshots.run_id = ?
                   WHERE jobs.job_id = ?""",
                (run_id, job_id),
            )
            config_row = await cursor.fetchone()
            if config_row is None:
                await db.rollback()
                return False
            mapped = cast(Mapping[str, object], config_row)
            raw_config, stored_hash, config_purpose, from_snapshot = _resolve_queued_config_source(
                mapped, job_id=job_id, run_id=run_id
            )
            if (from_snapshot and mapped["snapshot_trigger"] != trigger) or (
                stored_hash != config_hash
            ):
                await db.rollback()
                return False
            if (
                prepared_config is not None
                and prepared_config[0] == from_snapshot
                and prepared_config[1] == raw_config
            ):
                run_ciphertext = prepared_config[2]
            else:
                run_ciphertext = self._reencrypt_claimed_config(
                    raw_config,
                    purpose=config_purpose,
                    config_hash=config_hash,
                    run_id=run_id,
                )
            if run_ciphertext is None:
                await db.rollback()
                return False
            await db.execute(
                """INSERT INTO job_runs
                       (run_id, job_id, status, trigger, config_hash, config_yaml,
                        started_at, heartbeat_at)
                       VALUES (?, ?, 'running', ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    job_id,
                    trigger,
                    config_hash,
                    run_ciphertext,
                    timestamp,
                    timestamp,
                ),
            )
            await db.execute(
                "DELETE FROM queued_run_snapshots WHERE job_id = ? AND run_id = ?",
                (job_id, run_id),
            )
            return True

    async def heartbeat_run(self, job_id: str, run_id: str, heartbeat_at: datetime) -> None:
        """Refresh the expected active run without touching the parent timestamp."""

        async with self._write_tx() as db:
            cursor = await db.execute(
                """UPDATE job_runs
                   SET heartbeat_at = ?
                   WHERE job_id = ?
                     AND run_id = ?
                     AND status = 'running'
                     AND EXISTS (
                         SELECT 1 FROM jobs
                         WHERE jobs.job_id = job_runs.job_id
                           AND jobs.status = 'running'
                           AND jobs.current_run_id = job_runs.run_id
                     )""",
                (fmt_dt(heartbeat_at), job_id, run_id),
            )
            if cursor.rowcount != 1:
                raise RunOwnershipError("heartbeat", job_id, run_id)

    async def finalize_owned_run(
        self,
        job_id: str,
        run_id: str,
        status: str,
        record_count: int,
        error_count: int,
        completed_at: datetime,
        heartbeat_cutoff: datetime,
        *,
        webhook_delivery: WebhookDeliveryCreate | None = None,
    ) -> None:
        """Finalize the run, parent, and required intent in one CAS transaction."""

        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(f"Invalid terminal run status: {status!r}")
        if webhook_delivery is not None:
            validate_terminal_delivery(
                webhook_delivery, job_id=job_id, run_id=run_id, status=status
            )
        async with self._write_tx(immediate=True) as db:
            await _transition_running_run_terminal(
                db,
                operation="finalize",
                job_id=job_id,
                run_id=run_id,
                status=status,
                completed_at=completed_at,
                record_count=record_count,
                error_count=error_count,
                heartbeat_cutoff=heartbeat_cutoff,
                webhook_delivery=webhook_delivery,
                checkpoint="during_webhook_intent_transaction",
            )

    async def fail_owned_run(
        self,
        job_id: str,
        run_id: str,
        failed_at: datetime,
        heartbeat_cutoff: datetime | None = None,
        *,
        error_count: int = 0,
        webhook_delivery: WebhookDeliveryCreate | None = None,
    ) -> None:
        """Fail matching ownership with optional atomic terminal intent."""

        if webhook_delivery is not None:
            validate_terminal_delivery(
                webhook_delivery,
                job_id=job_id,
                run_id=run_id,
                status=JobStatus.failed.value,
            )
        failed_text = fmt_dt(failed_at)
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                "SELECT status FROM jobs WHERE job_id = ? AND current_run_id = ?",
                (job_id, run_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise RunOwnershipError("fail", job_id, run_id)
            job_status = str(row["status"])
            if job_status == JobStatus.queued.value:
                await insert_failed_queued_run(
                    db,
                    job_id=job_id,
                    run_id=run_id,
                    failed_at=failed_at,
                    error_count=error_count,
                    failure_code="preclaim_execution_failure",
                )
                cursor = await db.execute(
                    """UPDATE jobs
                       SET status = 'failed', updated_at = ?
                       WHERE job_id = ?
                         AND status = 'queued'
                         AND current_run_id = ?""",
                    (failed_text, job_id, run_id),
                )
                if cursor.rowcount != 1:
                    raise RunOwnershipError("fail", job_id, run_id)
                await commit_terminal_intent(
                    db,
                    webhook_delivery,
                    job_id=job_id,
                    run_id=run_id,
                    status=JobStatus.failed.value,
                    created_at=failed_at,
                )
                return
            if job_status != JobStatus.running.value:
                raise RunOwnershipError("fail", job_id, run_id)

            await _transition_running_run_terminal(
                db,
                operation="fail",
                job_id=job_id,
                run_id=run_id,
                status=JobStatus.failed.value,
                completed_at=failed_at,
                record_count=None,
                error_count=error_count,
                heartbeat_cutoff=heartbeat_cutoff,
                webhook_delivery=webhook_delivery,
            )

    async def queue_run(
        self,
        job_id: str,
        *,
        expected_status: str,
        expected_run_id: str | None,
        new_run_id: str,
        new_trigger: str,
        queued_at: datetime,
        stale_before: datetime | None = None,
        expected_config_yaml: str | None = None,
        require_schedule_enabled: bool = False,
    ) -> bool:
        """Queue a replacement only if the scheduler's observed state still holds."""

        if expected_status in {JobStatus.cancelled.value, JobStatus.deleting.value}:
            return False
        expected_hash: str | None = None
        prepared_snapshot: str | None = None
        if expected_config_yaml is not None:
            expected_hash, prepared_snapshot, _ = await prepare_config_crypto_async(
                expected_config_yaml, job_purpose=f"queued_run_snapshots.config_yaml:{new_run_id}"
            )
        params: list[object] = [
            fmt_dt(queued_at),
            new_run_id,
            new_trigger,
            job_id,
            expected_status,
            expected_run_id,
        ]
        stale_clause = ""
        if stale_before is not None:
            stale_clause = " AND (updated_at IS NULL OR updated_at <= ?)"
            params.append(fmt_dt(stale_before))
        config_clause = ""
        if expected_hash is not None:
            config_clause = " AND config_hash = ?"
            params.append(expected_hash)
        schedule_clause = " AND schedule_enabled = 1" if require_schedule_enabled else ""
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """UPDATE jobs
                   SET status = 'queued', updated_at = ?, current_run_id = ?,
                       current_trigger = ?
                   WHERE job_id = ?
                     AND status = ?
                     AND current_run_id IS ?"""
                + stale_clause
                + config_clause
                + schedule_clause,
                params,
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            await check_admission(db)
            if expected_hash is not None and prepared_snapshot is not None:
                config_hash = expected_hash
                snapshot_ciphertext = prepared_snapshot
            else:
                row = await (
                    await db.execute(
                        "SELECT config_yaml, config_hash FROM jobs WHERE job_id = ?",
                        (job_id,),
                    )
                ).fetchone()
                if row is None:  # pragma: no cover - transaction invariant
                    raise RuntimeError("Queued parent disappeared inside its transaction")
                config_hash = cast(str, row["config_hash"])
                config_yaml = self._reveal_verified(
                    cast(str, row["config_yaml"]),
                    purpose=f"jobs.config_yaml:{job_id}",
                    expected_hash=config_hash,
                )
                if config_yaml is None:
                    raise ValueError("Queued parent configuration hash mismatch")
                snapshot_ciphertext = protect_text(
                    config_yaml,
                    purpose=f"queued_run_snapshots.config_yaml:{new_run_id}",
                )
            await db.execute(
                "DELETE FROM queued_run_snapshots WHERE job_id = ? AND run_id != ?",
                (job_id, new_run_id),
            )
            await db.execute(
                """INSERT INTO queued_run_snapshots
                       (run_id, job_id, trigger, config_hash, config_yaml, queued_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    new_run_id,
                    job_id,
                    new_trigger,
                    config_hash,
                    snapshot_ciphertext,
                    fmt_dt(queued_at),
                ),
            )
            return True

    async def fail_queued_run(self, job_id: str, run_id: str, failed_at: datetime) -> bool:
        """Fail an enqueue attempt only while its delivery is still current."""

        async with self._write_tx(immediate=True) as db:
            return await fail_queued_job_and_record(
                db,
                job_id,
                run_id,
                failed_at=failed_at,
                failure_code="enqueue_failure",
            )

    async def rollback_queued_submission(self, job_id: str, run_id: str) -> bool:
        """Remove only a queued ad-hoc row whose Redis enqueue never succeeded."""

        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """SELECT 1 FROM jobs
                   WHERE job_id = ? AND status = 'queued' AND current_run_id = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM job_runs WHERE job_runs.job_id = jobs.job_id
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM webhook_deliveries
                         WHERE webhook_deliveries.job_id = jobs.job_id
                     )""",
                (job_id, run_id),
            )
            if await cursor.fetchone() is None:
                await db.rollback()
                return False
            await db.execute(
                "DELETE FROM scrape_idempotency WHERE job_id = ? AND run_id = ?",
                (job_id, run_id),
            )
            await db.execute(
                "DELETE FROM queued_run_snapshots WHERE job_id = ? AND run_id = ?",
                (job_id, run_id),
            )
            cursor = await db.execute(
                """DELETE FROM jobs
                   WHERE job_id = ? AND status = 'queued' AND current_run_id = ?""",
                (job_id, run_id),
            )
            if cursor.rowcount != 1:  # pragma: no cover - transaction invariant
                raise RuntimeError("Queued submission rollback lost ownership")
            return True
