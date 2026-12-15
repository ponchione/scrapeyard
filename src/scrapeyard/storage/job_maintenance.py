"""History retention and terminal webhook reconciliation mixin for jobs.db."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import cast

import aiosqlite

from scrapeyard.common.dt import fmt_dt, parse_dt
from scrapeyard.common.qualification import qualification_checkpoint
from scrapeyard.models.job import JobStatus
from scrapeyard.storage.job_lifecycle import OFFLOAD_CRYPTO_THRESHOLD_CHARS
from scrapeyard.storage.job_rows import _JobStoreBase
from scrapeyard.storage.secret_envelope import reveal_text
from scrapeyard.storage.types import (
    CleanupBacklogSnapshot,
    HistoryPruneResult,
    TerminalIntentAction,
    TerminalIntentReconcileResult,
    TerminalWebhookCandidate,
)
from scrapeyard.storage.webhook_outbox import (
    WebhookDeliveryCreate,
    insert_webhook_delivery,
)

TERMINAL_RUN_STATUSES = {
    JobStatus.complete.value,
    JobStatus.partial.value,
    JobStatus.failed.value,
}
# Keep the job_store logger name for continuity of operational log lines.
logger = logging.getLogger("scrapeyard.storage.job_store")


def validate_terminal_delivery(
    delivery: WebhookDeliveryCreate,
    *,
    job_id: str,
    run_id: str,
    status: str,
) -> None:
    event = f"job.{status}"
    if (
        delivery.job_id != job_id
        or delivery.run_id != run_id
        or delivery.event != event
        or delivery.payload.get("job_id") != job_id
        or delivery.payload.get("run_id") != run_id
        or delivery.payload.get("event") != event
        or delivery.payload.get("status") != status
    ):
        raise ValueError("Terminal webhook delivery does not match the owned job/run/status")


async def commit_terminal_intent(
    db: aiosqlite.Connection,
    delivery: WebhookDeliveryCreate | None,
    *,
    job_id: str,
    run_id: str,
    status: str,
    created_at: datetime,
    checkpoint: str | None = None,
) -> None:
    """Insert the optional terminal webhook intent, then commit the transaction."""
    intent_created = False
    if delivery is not None:
        intent_created = await insert_webhook_delivery(db, delivery, created_at=created_at)
        if checkpoint is not None:
            qualification_checkpoint(checkpoint)
    await db.commit()
    if delivery is not None:
        logger.info(
            "Terminal webhook intent persisted atomically "
            "job_id=%s run_id=%s event=%s delivery_id=%s "
            "terminal_status=%s recovery_action=%s",
            job_id,
            run_id,
            delivery.event,
            delivery.delivery_id,
            status,
            ("atomic_intent_created" if intent_created else "existing_intent_noop"),
        )


_ADHOC_CANDIDATES_SQL = """
    FROM (
        SELECT job_id FROM jobs
        WHERE schedule_cron IS NULL
          AND status IN ('complete', 'partial', 'failed', 'cancelled')
          AND updated_at IS NOT NULL
          AND updated_at <= ?
        UNION ALL
        SELECT job_id FROM jobs
        WHERE schedule_cron IS NULL
          AND status IN ('complete', 'partial', 'failed', 'cancelled')
          AND updated_at IS NULL
          AND created_at <= ?
        UNION ALL
        SELECT job_id FROM jobs
        WHERE schedule_cron IS NULL
          AND status = 'deleting'
          AND delete_results_on_delete = 0
    ) AS eligible
    CROSS JOIN jobs ON jobs.job_id = eligible.job_id
    WHERE NOT EXISTS (
        SELECT 1 FROM webhook_deliveries
        WHERE webhook_deliveries.job_id = jobs.job_id
          AND (
              webhook_deliveries.status NOT IN ('delivered', 'failed')
              OR webhook_deliveries.scrubbed_at IS NULL
              OR webhook_deliveries.scrubbed_at > ?
          )
    )
    AND NOT EXISTS (
        SELECT 1 FROM scrape_idempotency
        WHERE scrape_idempotency.job_id = jobs.job_id
          AND scrape_idempotency.expires_at > ?
    )
"""

_SCHEDULED_RANKED_CTE_SQL = """
    WITH ranked_runs AS (
        SELECT job_runs.job_id,
               job_runs.run_id,
               job_runs.started_at,
               job_runs.completed_at,
               job_runs.webhook_reconciled_at,
               jobs.current_run_id,
               ROW_NUMBER() OVER (
                   PARTITION BY job_runs.job_id
                   ORDER BY job_runs.started_at DESC, job_runs.run_id DESC
               ) AS rn
        FROM jobs
        CROSS JOIN job_runs ON job_runs.job_id = jobs.job_id
        WHERE jobs.schedule_cron IS NOT NULL
          AND job_runs.status IN ('complete', 'partial', 'failed')
    )
"""

_SCHEDULED_RANKED_WHERE_SQL = """
    WHERE ranked_runs.run_id IS NOT ranked_runs.current_run_id
      AND ranked_runs.webhook_reconciled_at IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM webhook_deliveries
          WHERE webhook_deliveries.job_id = ranked_runs.job_id
            AND webhook_deliveries.run_id = ranked_runs.run_id
            AND (
                webhook_deliveries.status NOT IN ('delivered', 'failed')
                OR webhook_deliveries.scrubbed_at IS NULL
                OR webhook_deliveries.scrubbed_at > ?
            )
      )
      AND (
          COALESCE(ranked_runs.completed_at, ranked_runs.started_at) <= ?
          OR ranked_runs.rn > ?
      )
"""


def _scheduled_history_eligibility_sql() -> str:
    """Scheduled runs safe to prune; parameters: tombstone, expired, offset (max_runs - 1).

    Callers join ``FROM jobs CROSS JOIN job_runs`` so the scan starts from
    the few scheduled jobs instead of every terminal run.
    """
    return """
            jobs.schedule_cron IS NOT NULL
            AND job_runs.status IN ('complete', 'partial', 'failed')
            AND job_runs.run_id IS NOT jobs.current_run_id
            AND job_runs.webhook_reconciled_at IS NOT NULL
            AND NOT EXISTS (
                SELECT 1 FROM webhook_deliveries
                WHERE webhook_deliveries.job_id = job_runs.job_id
                  AND webhook_deliveries.run_id = job_runs.run_id
                  AND (
                      webhook_deliveries.status NOT IN ('delivered', 'failed')
                      OR webhook_deliveries.scrubbed_at IS NULL
                      OR webhook_deliveries.scrubbed_at > ?
                  )
            )
            AND (
                COALESCE(job_runs.completed_at, job_runs.started_at) <= ?
                OR EXISTS (
                    SELECT 1
                    FROM job_runs AS newer_runs
                    WHERE newer_runs.job_id = job_runs.job_id
                      AND newer_runs.status IN ('complete', 'partial', 'failed')
                      AND (
                          newer_runs.started_at > job_runs.started_at
                          OR (
                              newer_runs.started_at = job_runs.started_at
                              AND newer_runs.run_id > job_runs.run_id
                          )
                      )
                    LIMIT 1 OFFSET ?
                )
            )
        """


async def _mark_terminal_webhook_reconciled(
    db: aiosqlite.Connection,
    candidate: TerminalWebhookCandidate,
) -> None:
    reconciled_at = candidate.completed_at or candidate.heartbeat_at
    cursor = await db.execute(
        """UPDATE job_runs
           SET webhook_reconciled_at = COALESCE(webhook_reconciled_at, ?)
           WHERE job_id = ?
             AND run_id = ?
             AND status = ?
             AND config_hash = ?""",
        (
            fmt_dt(reconciled_at),
            candidate.job_id,
            candidate.run_id,
            candidate.status.value,
            candidate.config_hash,
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("Terminal webhook reconciliation lost run ownership")


def _terminal_webhook_candidates(
    rows: list[Mapping[str, object]],
) -> list[TerminalWebhookCandidate]:
    """Decrypt each candidate row's config into a :class:`TerminalWebhookCandidate`."""

    candidates: list[TerminalWebhookCandidate] = []
    for row in rows:
        started_at = parse_dt(cast(str | None, row["started_at"]))
        heartbeat_at = parse_dt(cast(str | None, row["heartbeat_at"]))
        if started_at is None or heartbeat_at is None:
            raise ValueError(
                "Terminal run is missing required lifecycle timestamps "
                f"for job_id={row['job_id']!r} run_id={row['run_id']!r}"
            )
        stored_snapshot = cast(str | None, row["run_config_yaml"])
        if stored_snapshot is None:
            raw_ciphertext = cast(str, row["parent_config_yaml"])
            purpose = f"jobs.config_yaml:{cast(str, row['job_id'])}"
        else:
            raw_ciphertext = stored_snapshot
            purpose = f"job_runs.config_yaml:{cast(str, row['run_id'])}"
        config_yaml = reveal_text(raw_ciphertext, purpose=purpose)
        candidates.append(
            TerminalWebhookCandidate(
                job_id=cast(str, row["job_id"]),
                run_id=cast(str, row["run_id"]),
                status=JobStatus(cast(str, row["status"])),
                config_yaml=config_yaml,
                has_config_snapshot=stored_snapshot is not None,
                config_hash=cast(str, row["config_hash"]),
                started_at=started_at,
                heartbeat_at=heartbeat_at,
                completed_at=parse_dt(cast(str | None, row["completed_at"])),
                record_count=cast(int | None, row["record_count"]),
                error_count=cast(int, row["error_count"]),
                existing_delivery_id=cast(str | None, row["existing_delivery_id"]),
                existing_delivery_scrubbed_at=parse_dt(
                    cast(str | None, row["existing_delivery_scrubbed_at"])
                ),
                config_ciphertext=raw_ciphertext,
            )
        )
    return candidates


async def _fetch_terminal_webhook_config_row(
    db: aiosqlite.Connection,
    candidate: TerminalWebhookCandidate,
) -> tuple[str, str] | None:
    """Pre-read stored ciphertext on a readonly connection before BEGIN IMMEDIATE."""

    cursor = await db.execute(
        """SELECT job_runs.status AS run_status,
                  job_runs.config_hash,
                  job_runs.config_yaml AS run_config_yaml,
                  jobs.status AS parent_status,
                  jobs.config_yaml AS parent_config_yaml
           FROM job_runs
           JOIN jobs ON jobs.job_id = job_runs.job_id
           WHERE job_runs.job_id = ? AND job_runs.run_id = ?""",
        (candidate.job_id, candidate.run_id),
    )
    row = await cursor.fetchone()
    if (
        row is None
        or row["run_status"] != candidate.status.value
        or row["run_status"] not in TERMINAL_RUN_STATUSES
        or row["config_hash"] != candidate.config_hash
        or row["parent_status"] == JobStatus.deleting.value
    ):
        return None
    stored_snapshot = cast(str | None, row["run_config_yaml"])
    if candidate.has_config_snapshot:
        if stored_snapshot is None:
            return None
        return ("run", stored_snapshot)
    if stored_snapshot is not None:
        return None
    return ("parent", cast(str, row["parent_config_yaml"]))


def _compare_revealed_config(ciphertext: str, *, purpose: str, expected_yaml: str) -> bool:
    return reveal_text(ciphertext, purpose=purpose) == expected_yaml


async def _verify_terminal_webhook_config_async(
    candidate: TerminalWebhookCandidate,
    fetched: tuple[str, str] | None,
) -> tuple[str, str, bool] | None:
    """Decrypt and compare candidate config outside the write transaction."""

    if fetched is None:
        return None
    source, ciphertext = fetched
    if candidate.config_ciphertext and ciphertext == candidate.config_ciphertext:
        return source, ciphertext, True
    purpose = (
        f"job_runs.config_yaml:{candidate.run_id}"
        if source == "run"
        else f"jobs.config_yaml:{candidate.job_id}"
    )
    if len(ciphertext) >= OFFLOAD_CRYPTO_THRESHOLD_CHARS:
        matches = await asyncio.to_thread(
            _compare_revealed_config,
            ciphertext,
            purpose=purpose,
            expected_yaml=candidate.config_yaml,
        )
    else:
        matches = _compare_revealed_config(
            ciphertext,
            purpose=purpose,
            expected_yaml=candidate.config_yaml,
        )
    return source, ciphertext, matches


class _JobMaintenanceMixin(_JobStoreBase):
    """History retention, cleanup backlog summaries, and terminal webhook reconciliation."""

    async def summarize_cleanup_backlog(
        self,
        *,
        observed_at: datetime,
        adhoc_expired_before: datetime,
        scheduled_expired_before: datetime,
        tombstone_expired_before: datetime,
        max_scheduled_runs_per_job: int,
    ) -> dict[str, CleanupBacklogSnapshot]:
        """Count the idempotency records, ad-hoc jobs, and scheduled runs due for cleanup."""

        if max_scheduled_runs_per_job < 1:
            raise ValueError("Scheduled run retention count must be positive")
        observed_text = fmt_dt(observed_at)
        adhoc_expired_text = fmt_dt(adhoc_expired_before)
        tombstone_text = fmt_dt(tombstone_expired_before)
        queries = (
            (
                "idempotency_records",
                """SELECT COUNT(*) AS eligible_count,
                          MIN(expires_at) AS oldest_eligible_at
                   FROM scrape_idempotency
                   WHERE expires_at <= ?""",
                (observed_text,),
            ),
            (
                "adhoc_jobs",
                "SELECT COUNT(*) AS eligible_count, "
                "MIN(COALESCE(jobs.deletion_requested_at, jobs.updated_at, jobs.created_at)) "
                "AS oldest_eligible_at "
                + _ADHOC_CANDIDATES_SQL,
                (
                    adhoc_expired_text,
                    adhoc_expired_text,
                    tombstone_text,
                    observed_text,
                ),
            ),
            (
                "scheduled_runs",
                _SCHEDULED_RANKED_CTE_SQL
                + "SELECT COUNT(*) AS eligible_count, "
                + "MIN(COALESCE(ranked_runs.completed_at, ranked_runs.started_at)) "
                + "AS oldest_eligible_at FROM ranked_runs "
                + _SCHEDULED_RANKED_WHERE_SQL,
                (
                    tombstone_text,
                    fmt_dt(scheduled_expired_before),
                    max_scheduled_runs_per_job,
                ),
            ),
        )
        snapshots: dict[str, CleanupBacklogSnapshot] = {}
        async with self._read_db() as db:
            for name, sql, params in queries:
                cursor = await db.execute(sql, params)
                row = await cursor.fetchone()
                assert row is not None
                snapshots[name] = CleanupBacklogSnapshot(
                    int(row["eligible_count"]),
                    parse_dt(row["oldest_eligible_at"]),
                )
        return snapshots

    async def list_adhoc_jobs_for_retention(
        self,
        expired_before: datetime,
        *,
        idempotency_observed_at: datetime,
        tombstone_expired_before: datetime,
        limit: int,
    ) -> list[str]:
        if limit < 1:
            raise ValueError("Ad-hoc job cleanup limit must be positive")
        expired_text = fmt_dt(expired_before)
        async with self._read_db() as db:
            cursor = await db.execute(
                "SELECT jobs.job_id "
                + _ADHOC_CANDIDATES_SQL
                + """
                   ORDER BY COALESCE(
                                jobs.deletion_requested_at,
                                jobs.updated_at,
                                jobs.created_at
                            ),
                            jobs.job_id
                   LIMIT ?""",
                (
                    expired_text,
                    expired_text,
                    fmt_dt(tombstone_expired_before),
                    fmt_dt(idempotency_observed_at),
                    limit,
                ),
            )
            rows = await cursor.fetchall()
        return [str(row["job_id"]) for row in rows]

    async def list_scheduled_runs_for_retention(
        self,
        expired_before: datetime,
        *,
        tombstone_expired_before: datetime,
        max_runs_per_job: int,
        limit: int,
    ) -> list[tuple[str, str]]:
        if max_runs_per_job < 1 or limit < 1:
            raise ValueError("Scheduled run retention bounds must be positive")
        query = (
            _SCHEDULED_RANKED_CTE_SQL
            + "SELECT ranked_runs.job_id, ranked_runs.run_id FROM ranked_runs "
            + _SCHEDULED_RANKED_WHERE_SQL
            + " ORDER BY COALESCE(ranked_runs.completed_at, ranked_runs.started_at), "
            + "ranked_runs.job_id, ranked_runs.run_id LIMIT ?"
        )
        async with self._read_db() as db:
            cursor = await db.execute(
                query,
                (
                    fmt_dt(tombstone_expired_before),
                    fmt_dt(expired_before),
                    max_runs_per_job,
                    limit,
                ),
            )
            rows = await cursor.fetchall()
        return [(str(row["job_id"]), str(row["run_id"])) for row in rows]

    async def prune_scheduled_run_for_retention(
        self,
        job_id: str,
        run_id: str,
        *,
        expired_before: datetime,
        tombstone_expired_before: datetime,
        max_runs_per_job: int,
    ) -> HistoryPruneResult:
        if max_runs_per_job < 1:
            raise ValueError("Scheduled run retention count must be positive")
        query = (
            "SELECT 1 FROM job_runs "
            "JOIN jobs ON jobs.job_id = job_runs.job_id "
            "WHERE job_runs.job_id = ? AND job_runs.run_id = ? AND "
            + _scheduled_history_eligibility_sql()
        )
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                query,
                (
                    job_id,
                    run_id,
                    fmt_dt(tombstone_expired_before),
                    fmt_dt(expired_before),
                    max_runs_per_job - 1,
                ),
            )
            if await cursor.fetchone() is None:
                await db.rollback()
                return HistoryPruneResult(False)
            tombstones = await db.execute(
                """DELETE FROM webhook_deliveries
                   WHERE job_id = ? AND run_id = ?
                     AND status IN ('delivered', 'failed')
                     AND scrubbed_at <= ?""",
                (job_id, run_id, fmt_dt(tombstone_expired_before)),
            )
            pruned = await db.execute(
                """DELETE FROM job_runs
                   WHERE job_id = ? AND run_id = ?
                     AND status IN ('complete', 'partial', 'failed')""",
                (job_id, run_id),
            )
            if pruned.rowcount != 1:
                raise RuntimeError("Scheduled history pruning lost its selected run")
            return HistoryPruneResult(True, tombstones.rowcount)

    # --- Terminal webhook reconciliation ---

    async def list_terminal_webhook_candidates(
        self, limit: int | None = None
    ) -> list[TerminalWebhookCandidate]:
        # The OR in the WHERE clause keeps SQLite off the partial indexes, so
        # candidate_runs finds each branch's runs through its index first; the
        # WHERE clause still decides which of them are returned.
        query = """SELECT job_runs.job_id,
                          job_runs.run_id,
                          job_runs.status,
                          job_runs.config_hash,
                          job_runs.config_yaml AS run_config_yaml,
                          job_runs.started_at,
                          job_runs.heartbeat_at,
                          job_runs.completed_at,
                          job_runs.record_count,
                          job_runs.error_count,
                          job_runs.webhook_reconciliation_failed_at,
                          jobs.project,
                          jobs.name,
                          jobs.config_yaml AS parent_config_yaml,
                          jobs.status AS parent_status,
                          jobs.current_run_id,
                          webhook_deliveries.delivery_id AS existing_delivery_id,
                          webhook_deliveries.status AS existing_delivery_status,
                          webhook_deliveries.scrubbed_at AS existing_delivery_scrubbed_at
                   FROM (
                       SELECT run_id FROM job_runs
                       WHERE webhook_reconciled_at IS NULL
                         AND status IN ('complete', 'partial', 'failed')
                       UNION
                       SELECT job_runs.run_id FROM jobs
                       JOIN job_runs
                         ON job_runs.job_id = jobs.job_id
                        AND job_runs.run_id = jobs.current_run_id
                       WHERE jobs.status IN ('queued', 'running')
                         AND jobs.current_run_id IS NOT NULL
                         AND jobs.status = 'running'
                   ) AS candidate_runs
                   CROSS JOIN job_runs ON job_runs.run_id = candidate_runs.run_id
                   JOIN jobs ON jobs.job_id = job_runs.job_id
                   LEFT JOIN webhook_deliveries
                     ON webhook_deliveries.delivery_id = (
                         SELECT candidate_delivery.delivery_id
                         FROM webhook_deliveries AS candidate_delivery
                         WHERE candidate_delivery.job_id = job_runs.job_id
                           AND candidate_delivery.run_id = job_runs.run_id
                           AND candidate_delivery.event = 'job.' || job_runs.status
                         ORDER BY candidate_delivery.created_at ASC,
                                  candidate_delivery.delivery_id ASC
                         LIMIT 1
                     )
                   WHERE job_runs.status IN ('complete', 'partial', 'failed')
                     AND jobs.status != 'deleting'
                     AND (
                         job_runs.webhook_reconciled_at IS NULL
                         OR (
                             jobs.status = 'running'
                             AND jobs.current_run_id = job_runs.run_id
                         )
                     )
                   ORDER BY
                            CASE
                                WHEN job_runs.webhook_reconciliation_failed_at IS NULL
                                THEN 0 ELSE 1
                            END ASC,
                            COALESCE(
                                job_runs.webhook_reconciliation_failed_at,
                                job_runs.completed_at,
                                job_runs.started_at
                            ) ASC,
                            job_runs.job_id ASC,
                            job_runs.run_id ASC"""
        parameters: tuple[int, ...] = ()
        if limit is not None:
            if limit < 1:
                raise ValueError("limit must be positive")
            query += " LIMIT ?"
            parameters = (limit,)
        async with self._read_db() as db:
            cursor = await db.execute(query, parameters)
            rows = cast(list[Mapping[str, object]], await cursor.fetchall())
        return _terminal_webhook_candidates(rows)

    async def reconcile_terminal_webhook_candidate(
        self,
        candidate: TerminalWebhookCandidate,
        webhook_delivery: WebhookDeliveryCreate | None,
    ) -> TerminalIntentReconcileResult:
        async with self._read_db() as db:
            fetched = await _fetch_terminal_webhook_config_row(db, candidate)
        verified_config = await _verify_terminal_webhook_config_async(candidate, fetched)
        async with self._write_tx(immediate=True) as db:
            cursor = await db.execute(
                """SELECT job_runs.status AS run_status,
                          job_runs.config_hash,
                          job_runs.config_yaml AS run_config_yaml,
                          jobs.status AS parent_status,
                          jobs.current_run_id,
                          jobs.config_yaml AS parent_config_yaml
                   FROM job_runs
                   JOIN jobs ON jobs.job_id = job_runs.job_id
                   WHERE job_runs.job_id = ? AND job_runs.run_id = ?""",
                (candidate.job_id, candidate.run_id),
            )
            row = await cursor.fetchone()
            if (
                row is None
                or row["run_status"] != candidate.status.value
                or row["run_status"] not in TERMINAL_RUN_STATUSES
                or row["config_hash"] != candidate.config_hash
                or row["parent_status"] == JobStatus.deleting.value
            ):
                await db.rollback()
                return TerminalIntentReconcileResult(TerminalIntentAction.race_noop)

            stored_snapshot = cast(str | None, row["run_config_yaml"])
            if (stored_snapshot is not None) != candidate.has_config_snapshot:
                config_matches = False
            else:
                source = "run" if stored_snapshot is not None else "parent"
                current_ciphertext = (
                    stored_snapshot
                    if stored_snapshot is not None
                    else cast(str, row["parent_config_yaml"])
                )
                purpose = (
                    f"job_runs.config_yaml:{candidate.run_id}"
                    if stored_snapshot is not None
                    else f"jobs.config_yaml:{candidate.job_id}"
                )
                if verified_config is not None and verified_config[:2] == (
                    source,
                    current_ciphertext,
                ):
                    config_matches = verified_config[2]
                else:
                    config_matches = (
                        bool(candidate.config_ciphertext)
                        and current_ciphertext == candidate.config_ciphertext
                    ) or reveal_text(current_ciphertext, purpose=purpose) == candidate.config_yaml
            if not config_matches:
                await db.rollback()
                return TerminalIntentReconcileResult(TerminalIntentAction.race_noop)

            parent_converged = False
            if (
                row["current_run_id"] == candidate.run_id
                and row["parent_status"] == JobStatus.running.value
            ):
                cursor = await db.execute(
                    """UPDATE jobs
                       SET status = ?, updated_at = ?
                       WHERE job_id = ?
                         AND status = 'running'
                         AND current_run_id = ?""",
                    (
                        candidate.status.value,
                        fmt_dt(candidate.completed_at or candidate.heartbeat_at),
                        candidate.job_id,
                        candidate.run_id,
                    ),
                )
                if cursor.rowcount != 1:
                    await db.rollback()
                    return TerminalIntentReconcileResult(TerminalIntentAction.race_noop)
                parent_converged = True

            event = f"job.{candidate.status.value}"
            cursor = await db.execute(
                """SELECT delivery_id
                   FROM webhook_deliveries
                   WHERE job_id = ? AND run_id = ? AND event = ?
                   ORDER BY created_at ASC, delivery_id ASC
                   LIMIT 1""",
                (candidate.job_id, candidate.run_id, event),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                await _mark_terminal_webhook_reconciled(db, candidate)
                return TerminalIntentReconcileResult(
                    TerminalIntentAction.existing,
                    parent_converged=parent_converged,
                    delivery_id=str(existing["delivery_id"]),
                )

            if webhook_delivery is None:
                await _mark_terminal_webhook_reconciled(db, candidate)
                return TerminalIntentReconcileResult(
                    TerminalIntentAction.not_required,
                    parent_converged=parent_converged,
                )

            validate_terminal_delivery(
                webhook_delivery,
                job_id=candidate.job_id,
                run_id=candidate.run_id,
                status=candidate.status.value,
            )
            created = await insert_webhook_delivery(
                db,
                webhook_delivery,
                created_at=candidate.completed_at or candidate.heartbeat_at,
            )
            if not created:
                cursor = await db.execute(
                    """SELECT job_id, run_id, event
                       FROM webhook_deliveries
                       WHERE delivery_id = ?""",
                    (webhook_delivery.delivery_id,),
                )
                collision = await cursor.fetchone()
                if (
                    collision is None
                    or collision["job_id"] != candidate.job_id
                    or collision["run_id"] != candidate.run_id
                    or collision["event"] != event
                ):
                    raise RuntimeError(
                        "Deterministic webhook delivery ID collided with another event"
                    )
            await _mark_terminal_webhook_reconciled(db, candidate)
            return TerminalIntentReconcileResult(
                (TerminalIntentAction.created if created else TerminalIntentAction.existing),
                parent_converged=parent_converged,
                delivery_id=webhook_delivery.delivery_id,
            )

    async def mark_terminal_webhook_reconciliation_failure(
        self, job_id: str, run_id: str, failed_at: datetime
    ) -> bool:
        async with self._write_tx() as db:
            cursor = await db.execute(
                """UPDATE job_runs
                   SET webhook_reconciliation_failed_at = ?
                   WHERE job_id = ? AND run_id = ?
                     AND status IN ('complete', 'partial', 'failed')
                     AND webhook_reconciled_at IS NULL""",
                (fmt_dt(failed_at), job_id, run_id),
            )
            return cursor.rowcount == 1
