"""Durable SQLite webhook outbox storage."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, TypeVar, cast

import aiosqlite

from scrapeyard.common.dt import as_utc, fmt_dt, parse_dt
from scrapeyard.common.time import utc_now
from scrapeyard.storage.database import db_transaction, get_db
from scrapeyard.storage.secret_envelope import protect_text, reveal_text
from scrapeyard.storage.types import CleanupBacklogSnapshot

logger = logging.getLogger(__name__)


class WebhookDeliveryStatus(str, Enum):
    """Persistent webhook delivery states."""

    pending = "pending"
    delivered = "delivered"
    failed = "failed"


class WebhookFailureReason(str, Enum):
    """Stable terminal dead-letter reason codes."""

    attempt_exhausted = "attempt_exhausted"
    age_exhausted = "age_exhausted"
    permanent_http_response = "permanent_http_response"
    unsafe_url = "unsafe_url"
    non_retryable_failure = "non_retryable_failure"
    decode_failure = "decode_failure"


@dataclass(frozen=True, slots=True)
class WebhookDeliveryCreate:
    """Values needed to enqueue a new durable webhook delivery."""

    delivery_id: str
    job_id: str
    run_id: str | None
    event: str
    url: str
    headers: dict[str, str]
    timeout_seconds: float
    payload: dict[str, Any]
    next_attempt_at: datetime


@dataclass(frozen=True, slots=True)
class WebhookDeliveryHeader:
    """Unencrypted scheduling metadata for one pending webhook delivery."""

    delivery_id: str
    job_id: str
    run_id: str | None
    event: str
    attempts: int
    next_attempt_at: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class WebhookDelivery:
    """A stored webhook delivery or scrubbed terminal tombstone row."""

    delivery_id: str
    job_id: str
    run_id: str | None
    event: str
    url: str
    headers: dict[str, str]
    timeout_seconds: float
    payload: dict[str, Any]
    status: WebhookDeliveryStatus
    attempts: int
    next_attempt_at: datetime
    last_attempt_at: datetime | None
    delivered_at: datetime | None
    failed_at: datetime | None
    failure_reason: WebhookFailureReason | None
    last_error: str | None
    scrubbed_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class WebhookOutboxSummary:
    """Bounded-cost operational summary of durable outbox state."""

    pending: int
    delivered: int
    failed: int
    oldest_pending_age_seconds: float | None
    pending_attempts_min: int | None
    pending_attempts_max: int | None
    pending_attempts_total: int


@dataclass(frozen=True, slots=True)
class WebhookRetentionSummary:
    """Counts from one bounded terminal secret-scrubbing pass."""

    delivered_scrubbed: int = 0
    failed_scrubbed: int = 0


_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class _RowDecodeResult[T]:
    """A decoded row value or sanitized identity for a malformed row."""

    value: T | None
    delivery_id: str | None
    error_type: str | None


WEBHOOK_HEADER_COLUMNS = (
    "delivery_id",
    "job_id",
    "run_id",
    "event",
    "attempts",
    "next_attempt_at",
    "created_at",
)


WEBHOOK_DELIVERY_COLUMNS = (
    "delivery_id",
    "job_id",
    "run_id",
    "event",
    "url",
    "headers_json",
    "timeout_seconds",
    "payload_json",
    "status",
    "attempts",
    "next_attempt_at",
    "last_attempt_at",
    "delivered_at",
    "failed_at",
    "failure_reason",
    "last_error",
    "scrubbed_at",
    "created_at",
    "updated_at",
)


def _dumps_json(value: dict[str, Any] | dict[str, str]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


async def insert_webhook_delivery(
    db: aiosqlite.Connection,
    delivery: WebhookDeliveryCreate,
    *,
    created_at: datetime,
) -> bool:
    """Insert one logical delivery without committing the caller's transaction."""

    if delivery.payload.get("delivery_id") != delivery.delivery_id:
        raise ValueError("Webhook payload delivery_id must match the durable row ID")
    cursor = await db.execute(
        """INSERT OR IGNORE INTO webhook_deliveries
           (delivery_id, job_id, run_id, event, url, headers_json,
            timeout_seconds, payload_json, status, attempts, next_attempt_at,
            last_attempt_at, delivered_at, failed_at, failure_reason, last_error,
            scrubbed_at, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, NULL, NULL,
                   NULL, NULL, NULL, ?, ?)""",
        (
            delivery.delivery_id,
            delivery.job_id,
            delivery.run_id,
            delivery.event,
            protect_text(
                delivery.url,
                purpose=f"webhook.url:{delivery.delivery_id}",
            ),
            protect_text(
                _dumps_json(delivery.headers),
                purpose=f"webhook.headers_json:{delivery.delivery_id}",
            ),
            delivery.timeout_seconds,
            protect_text(
                _dumps_json(delivery.payload),
                purpose=f"webhook.payload_json:{delivery.delivery_id}",
            ),
            fmt_dt(delivery.next_attempt_at),
            fmt_dt(created_at),
            fmt_dt(created_at),
        ),
    )
    return cursor.rowcount == 1


def _loads_dict(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("Stored webhook JSON payload is not an object")
    return cast(dict[str, Any], parsed)


def _loads_headers(value: str) -> dict[str, str]:
    parsed = _loads_dict(value)
    return {str(key): str(item) for key, item in parsed.items()}


def _require_dt(value: str | None, column: str) -> datetime:
    parsed = parse_dt(value)
    if parsed is None:
        raise ValueError(f"Stored webhook delivery missing {column}")
    return parsed


def row_to_webhook_delivery(row: Mapping[str, Any]) -> WebhookDelivery:
    """Decode a SQLite row into a webhook delivery model."""

    delivery_id = str(row["delivery_id"])
    reason_value = row["failure_reason"]
    return WebhookDelivery(
        delivery_id=delivery_id,
        job_id=str(row["job_id"]),
        run_id=None if row["run_id"] is None else str(row["run_id"]),
        event=str(row["event"]),
        url=reveal_text(
            str(row["url"]),
            purpose=f"webhook.url:{delivery_id}",
        ),
        headers=_loads_headers(
            reveal_text(
                str(row["headers_json"]),
                purpose=f"webhook.headers_json:{delivery_id}",
            )
        ),
        timeout_seconds=float(row["timeout_seconds"]),
        payload=_loads_dict(
            reveal_text(
                str(row["payload_json"]),
                purpose=f"webhook.payload_json:{delivery_id}",
            )
        ),
        status=WebhookDeliveryStatus(str(row["status"])),
        attempts=int(row["attempts"]),
        next_attempt_at=_require_dt(
            cast(str | None, row["next_attempt_at"]),
            "next_attempt_at",
        ),
        last_attempt_at=parse_dt(cast(str | None, row["last_attempt_at"])),
        delivered_at=parse_dt(cast(str | None, row["delivered_at"])),
        failed_at=parse_dt(cast(str | None, row["failed_at"])),
        failure_reason=(None if reason_value is None else WebhookFailureReason(str(reason_value))),
        last_error=(
            None
            if row["last_error"] is None
            else reveal_text(
                str(row["last_error"]),
                purpose=f"webhook.last_error:{delivery_id}",
            )
        ),
        scrubbed_at=parse_dt(cast(str | None, row["scrubbed_at"])),
        created_at=_require_dt(cast(str | None, row["created_at"]), "created_at"),
        updated_at=_require_dt(cast(str | None, row["updated_at"]), "updated_at"),
    )


def row_to_webhook_delivery_header(row: Mapping[str, Any]) -> WebhookDeliveryHeader:
    """Decode unencrypted scheduling metadata without decrypting secret fields."""

    return WebhookDeliveryHeader(
        delivery_id=str(row["delivery_id"]),
        job_id=str(row["job_id"]),
        run_id=None if row["run_id"] is None else str(row["run_id"]),
        event=str(row["event"]),
        attempts=int(row["attempts"]),
        next_attempt_at=_require_dt(
            cast(str | None, row["next_attempt_at"]),
            "next_attempt_at",
        ),
        created_at=_require_dt(cast(str | None, row["created_at"]), "created_at"),
    )


def _decode_row(
    row: Mapping[str, Any],
    decoder: Callable[[Mapping[str, Any]], _T],
) -> _RowDecodeResult[_T]:
    try:
        return _RowDecodeResult(decoder(row), None, None)
    except (KeyError, TypeError, ValueError) as exc:
        raw_delivery_id = _row_value(row, "delivery_id")
        return _RowDecodeResult(
            None,
            None if raw_delivery_id is None else str(raw_delivery_id),
            type(exc).__name__,
        )


def _row_value(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _validate_limit(limit: int) -> None:
    if limit < 1:
        raise ValueError("Webhook outbox query limit must be positive")


class SQLiteWebhookOutboxStore:
    """SQLite-backed durable webhook outbox using jobs.db."""

    async def list_due_pending_headers(
        self,
        *,
        now: datetime,
        limit: int,
        exclude_ids: Collection[str] = (),
    ) -> list[WebhookDeliveryHeader]:
        """Return lightweight due scheduling headers without decrypting payloads.

        Rows that cannot be decoded are dead-lettered and left out, so a batch
        can hold fewer than *limit* while more rows are due.
        """

        _validate_limit(limit)
        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                f"""SELECT {', '.join(WEBHOOK_HEADER_COLUMNS)}
                    FROM webhook_deliveries
                    WHERE status = 'pending' AND next_attempt_at <= ?
                      AND delivery_id NOT IN (SELECT value FROM json_each(?))
                    ORDER BY next_attempt_at ASC, created_at ASC, delivery_id ASC
                    LIMIT ?""",
                (fmt_dt(now), json.dumps(list(exclude_ids)), limit),
            )
            rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
        decoded = [_decode_row(row, row_to_webhook_delivery_header) for row in rows]
        malformed = [result for result in decoded if result.value is None]
        if malformed:
            failed_at = utc_now()
            async with get_db("jobs.db") as db, db_transaction(db):
                for bad in malformed:
                    await self._quarantine_malformed_row(
                        db,
                        bad.delivery_id,
                        bad.error_type,
                        failed_at=failed_at,
                    )
        return [result.value for result in decoded if result.value is not None]

    async def next_pending_wakeup(
        self,
        *,
        exclude_ids: Collection[str] = (),
    ) -> datetime | None:
        """Return the earliest pending due time, leaving out *exclude_ids*."""

        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT next_attempt_at FROM webhook_deliveries
                   WHERE status = 'pending'
                     AND delivery_id NOT IN (SELECT value FROM json_each(?))
                   ORDER BY next_attempt_at ASC LIMIT 1""",
                (json.dumps(list(exclude_ids)),),
            )
            row = await cursor.fetchone()
        return None if row is None else parse_dt(cast(str | None, row[0]))

    async def summarize(self, *, now: datetime | None = None) -> WebhookOutboxSummary:
        """Return status counts, oldest pending age, and pending attempt range."""

        observed_at = now or utc_now()
        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                "SELECT status, COUNT(*) FROM webhook_deliveries GROUP BY status"
            )
            counts = {str(row[0]): int(row[1]) for row in await cursor.fetchall()}
            pending = counts.get(WebhookDeliveryStatus.pending.value, 0)
            pending_row = None
            if pending:
                cursor = await db.execute(
                    """SELECT MIN(created_at), MIN(attempts), MAX(attempts), SUM(attempts)
                       FROM webhook_deliveries
                       WHERE status = 'pending'"""
                )
                pending_row = await cursor.fetchone()
        oldest = None if pending_row is None else parse_dt(cast(str | None, pending_row[0]))
        oldest_age = (
            None
            if oldest is None
            else max(0.0, (as_utc(observed_at) - as_utc(oldest)).total_seconds())
        )
        return WebhookOutboxSummary(
            pending=pending,
            delivered=counts.get(WebhookDeliveryStatus.delivered.value, 0),
            failed=counts.get(WebhookDeliveryStatus.failed.value, 0),
            oldest_pending_age_seconds=oldest_age,
            pending_attempts_min=(
                None if pending_row is None or pending_row[1] is None else int(pending_row[1])
            ),
            pending_attempts_max=(
                None if pending_row is None or pending_row[2] is None else int(pending_row[2])
            ),
            pending_attempts_total=(
                0 if pending_row is None or pending_row[3] is None else int(pending_row[3])
            ),
        )

    async def begin_attempt(
        self,
        delivery_id: str,
        *,
        expected_attempts: int,
        attempted_at: datetime,
    ) -> WebhookDelivery | None:
        """Durably reserve one attempt with a pending-state compare-and-set."""

        attempted_text = fmt_dt(attempted_at)
        async with (
            get_db("jobs.db") as db,
            db_transaction(db, immediate=True),
        ):
            cursor = await db.execute(
                f"""UPDATE webhook_deliveries
                    SET attempts = attempts + 1,
                        last_attempt_at = ?,
                        updated_at = ?
                    WHERE delivery_id = ?
                      AND status = 'pending'
                      AND attempts = ?
                    RETURNING {', '.join(WEBHOOK_DELIVERY_COLUMNS)}""",
                (
                    attempted_text,
                    attempted_text,
                    delivery_id,
                    expected_attempts,
                ),
            )
            try:
                row = await cursor.fetchone()
            finally:
                await cursor.close()
            if row is None:
                await db.rollback()
                return None
        decoded = _decode_row(cast(Mapping[str, Any], row), row_to_webhook_delivery)
        if decoded.value is not None:
            return decoded.value
        await self.quarantine_malformed_delivery(
            decoded.delivery_id or delivery_id,
            failed_at=attempted_at,
            decode_error_type=decoded.error_type or "UnknownDecodeError",
        )
        return None

    async def quarantine_malformed_delivery(
        self,
        delivery_id: str,
        *,
        failed_at: datetime,
        decode_error_type: str,
    ) -> bool:
        """Atomically dead-letter and scrub one undecodable pending row."""

        async with get_db("jobs.db") as db, db_transaction(db):
            return await self._quarantine_malformed_row(
                db,
                delivery_id,
                decode_error_type,
                failed_at=failed_at,
            )

    async def mark_delivered(
        self,
        delivery_id: str,
        *,
        delivered_at: datetime,
        expected_attempts: int,
    ) -> bool:
        """Transition a pending row to delivered; terminal rows never reset."""

        assignments = [
            "status = 'delivered'",
            "delivered_at = ?",
            "failed_at = NULL",
            "failure_reason = NULL",
            "last_error = NULL",
            "updated_at = ?",
        ]
        params: list[object] = [fmt_dt(delivered_at), fmt_dt(delivered_at)]
        return await self._pending_update(
            delivery_id,
            assignments=assignments,
            params=params,
            expected_attempts=expected_attempts,
        )

    async def mark_retryable_failure(
        self,
        delivery_id: str,
        *,
        attempted_at: datetime,
        next_attempt_at: datetime,
        last_error: str,
        expected_attempts: int,
    ) -> bool:
        """Keep a pending row scheduled after a transient failure."""

        assignments = [
            "next_attempt_at = ?",
            "last_error = ?",
            "updated_at = ?",
        ]
        params: list[object] = [
            fmt_dt(next_attempt_at),
            protect_text(
                last_error,
                purpose=f"webhook.last_error:{delivery_id}",
            ),
            fmt_dt(attempted_at),
        ]
        return await self._pending_update(
            delivery_id,
            assignments=assignments,
            params=params,
            expected_attempts=expected_attempts,
        )

    async def mark_failed(
        self,
        delivery_id: str,
        *,
        failed_at: datetime,
        reason: WebhookFailureReason,
        last_error: str | None,
        expected_attempts: int,
    ) -> bool:
        """Dead-letter a pending row with a stable machine-readable reason."""

        assignments = [
            "status = 'failed'",
            "delivered_at = NULL",
            "failed_at = ?",
            "failure_reason = ?",
            "last_error = ?",
            "updated_at = ?",
        ]
        params: list[object] = [
            fmt_dt(failed_at),
            reason.value,
            (
                None
                if last_error is None
                else protect_text(
                    last_error,
                    purpose=f"webhook.last_error:{delivery_id}",
                )
            ),
            fmt_dt(failed_at),
        ]
        return await self._pending_update(
            delivery_id,
            assignments=assignments,
            params=params,
            expected_attempts=expected_attempts,
        )

    async def scrub_terminal_deliveries(
        self,
        *,
        delivered_before: datetime,
        failed_before: datetime,
        scrubbed_at: datetime,
        limit: int,
    ) -> WebhookRetentionSummary:
        """Scrub bounded terminal rows while retaining logical tombstones."""

        _validate_limit(limit)
        async with (
            get_db("jobs.db") as db,
            db_transaction(db, immediate=True),
        ):
            cursor = await db.execute(
                """SELECT delivery_id, status
                   FROM webhook_deliveries
                   WHERE scrubbed_at IS NULL
                     AND (
                         (status = 'delivered' AND delivered_at <= ?)
                         OR (
                             status = 'failed'
                             AND delivered_at IS NULL
                             AND failed_at <= ?
                         )
                     )
                   ORDER BY COALESCE(delivered_at, failed_at), delivery_id
                   LIMIT ?""",
                (fmt_dt(delivered_before), fmt_dt(failed_before), limit),
            )
            rows = list(await cursor.fetchall())
            if rows:
                scrubbed_text = fmt_dt(scrubbed_at)
                await db.execute(
                    """UPDATE webhook_deliveries
                       SET url = '',
                           headers_json = '{}',
                           timeout_seconds = 0,
                           payload_json = '{}',
                           last_error = NULL,
                           scrubbed_at = ?,
                           updated_at = ?
                       WHERE delivery_id IN (SELECT value FROM json_each(?))""",
                    (
                        scrubbed_text,
                        scrubbed_text,
                        json.dumps([row["delivery_id"] for row in rows]),
                    ),
                )
        delivered = sum(row["status"] == WebhookDeliveryStatus.delivered.value for row in rows)
        return WebhookRetentionSummary(
            delivered_scrubbed=delivered,
            failed_scrubbed=len(rows) - delivered,
        )

    async def summarize_cleanup_backlog(
        self,
        *,
        delivered_before: datetime,
        failed_before: datetime,
    ) -> dict[str, CleanupBacklogSnapshot]:
        """Return exact terminal-secret backlog using the scrub predicate."""

        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT COUNT(*) AS eligible_count,
                          MIN(COALESCE(delivered_at, failed_at)) AS oldest_eligible_at
                   FROM webhook_deliveries
                   WHERE scrubbed_at IS NULL
                     AND (
                         (status = 'delivered' AND delivered_at <= ?)
                         OR (
                             status = 'failed'
                             AND delivered_at IS NULL
                             AND failed_at <= ?
                         )
                     )""",
                (fmt_dt(delivered_before), fmt_dt(failed_before)),
            )
            row = await cursor.fetchone()
        assert row is not None
        return {
            "terminal_webhooks": CleanupBacklogSnapshot(
                int(row["eligible_count"]),
                parse_dt(row["oldest_eligible_at"]),
            )
        }

    @staticmethod
    async def _quarantine_malformed_row(
        db: aiosqlite.Connection,
        delivery_id: str | None,
        error_type: str | None,
        *,
        failed_at: datetime,
    ) -> bool:
        if delivery_id is None:
            return False
        failed_at_text = fmt_dt(failed_at)
        cursor = await db.execute(
            """UPDATE webhook_deliveries
               SET url = '',
                   headers_json = '{}',
                   timeout_seconds = 0,
                   payload_json = '{}',
                   status = 'failed',
                   attempts = CASE
                       WHEN typeof(attempts) = 'integer' AND attempts >= 0
                           THEN attempts
                       ELSE 0
                   END,
                   next_attempt_at = ?,
                   last_attempt_at = NULL,
                   delivered_at = NULL,
                   failed_at = ?,
                   failure_reason = 'decode_failure',
                   last_error = NULL,
                   scrubbed_at = ?,
                   created_at = ?,
                   updated_at = ?
               WHERE delivery_id = ? AND status = 'pending'""",
            (
                failed_at_text,
                failed_at_text,
                failed_at_text,
                failed_at_text,
                failed_at_text,
                delivery_id,
            ),
        )
        transitioned = cursor.rowcount == 1
        if transitioned:
            logger.error(
                "Webhook delivery quarantined delivery_id=%r "
                "decode_error_type=%s reason_code=decode_failure "
                "recovery_action=scrub_terminal_corrupt_row",
                delivery_id,
                error_type or "UnknownDecodeError",
            )
        return transitioned

    async def _pending_update(
        self,
        delivery_id: str,
        *,
        assignments: list[str],
        params: list[object],
        expected_attempts: int,
    ) -> bool:
        async with get_db("jobs.db") as db, db_transaction(db):
            cursor = await db.execute(
                f"UPDATE webhook_deliveries SET {', '.join(assignments)} "
                "WHERE delivery_id = ? AND status = 'pending' AND attempts = ?",
                (*params, delivery_id, expected_attempts),
            )
        return cursor.rowcount == 1
