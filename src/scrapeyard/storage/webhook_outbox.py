"""Durable SQLite webhook outbox storage."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, cast

import aiosqlite

from scrapeyard.common.dt import fmt_dt, parse_dt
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

    @property
    def is_scrubbed(self) -> bool:
        return self.scrubbed_at is not None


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


@dataclass(frozen=True, slots=True)
class WebhookDecodeResult:
    """A decoded delivery or sanitized identity for a malformed row."""

    delivery: WebhookDelivery | None
    delivery_id: str | None
    error_type: str | None


@dataclass(frozen=True, slots=True)
class _WebhookHeaderDecodeResult:
    header: WebhookDeliveryHeader | None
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
_MAX_SQL_EXCLUDE_IDS = 500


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


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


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


def _decode_webhook_header(row: Mapping[str, Any]) -> _WebhookHeaderDecodeResult:
    try:
        return _WebhookHeaderDecodeResult(row_to_webhook_delivery_header(row), None, None)
    except (KeyError, TypeError, ValueError) as exc:
        raw_delivery_id = _row_value(row, "delivery_id")
        return _WebhookHeaderDecodeResult(
            None,
            None if raw_delivery_id is None else str(raw_delivery_id),
            type(exc).__name__,
        )


def _decode_webhook_delivery(row: Mapping[str, Any]) -> WebhookDecodeResult:
    try:
        return WebhookDecodeResult(row_to_webhook_delivery(row), None, None)
    except (KeyError, TypeError, ValueError) as exc:
        raw_delivery_id = _row_value(row, "delivery_id")
        return WebhookDecodeResult(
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

    async def list_due_pending(
        self,
        *,
        now: datetime,
        limit: int,
    ) -> list[WebhookDelivery]:
        """Return only due pending rows in one bounded deterministic batch."""

        _validate_limit(limit)
        return await self._fetch_deliveries(
            f"SELECT {', '.join(WEBHOOK_DELIVERY_COLUMNS)} "
            "FROM webhook_deliveries "
            "WHERE status = 'pending' AND next_attempt_at <= ? "
            "ORDER BY next_attempt_at ASC, created_at ASC, delivery_id ASC",
            (fmt_dt(now),),
            limit=limit,
        )

    async def list_exhausted_pending(
        self,
        *,
        attempts_gte: int,
        created_at_lte: datetime,
        limit: int,
    ) -> list[WebhookDelivery]:
        """Return bounded pending rows already exhausted by attempts or age."""

        _validate_limit(limit)
        return await self._fetch_deliveries(
            f"SELECT {', '.join(WEBHOOK_DELIVERY_COLUMNS)} "
            "FROM webhook_deliveries "
            "WHERE status = 'pending' AND (attempts >= ? OR created_at <= ?) "
            "ORDER BY created_at ASC, delivery_id ASC",
            (attempts_gte, fmt_dt(created_at_lte)),
            limit=limit,
        )

    async def list_due_pending_headers(
        self,
        *,
        now: datetime,
        limit: int,
        exclude_ids: Collection[str] = (),
    ) -> list[WebhookDeliveryHeader]:
        """Return lightweight due scheduling headers without decrypting payloads."""

        _validate_limit(limit)
        return await self._fetch_headers(
            where_clause="status = 'pending' AND next_attempt_at <= ?",
            order_by="next_attempt_at ASC, created_at ASC, delivery_id ASC",
            params=(fmt_dt(now),),
            limit=limit,
            exclude_ids=exclude_ids,
        )

    async def list_exhausted_pending_headers(
        self,
        *,
        attempts_gte: int,
        created_at_lte: datetime,
        limit: int,
        exclude_ids: Collection[str] = (),
    ) -> list[WebhookDeliveryHeader]:
        """Return lightweight exhausted scheduling headers without decrypting payloads."""

        _validate_limit(limit)
        return await self._fetch_headers(
            where_clause="status = 'pending' AND (attempts >= ? OR created_at <= ?)",
            order_by="created_at ASC, delivery_id ASC",
            params=(attempts_gte, fmt_dt(created_at_lte)),
            limit=limit,
            exclude_ids=exclude_ids,
        )

    async def next_pending_due_at(self) -> datetime | None:
        """Return the earliest pending schedule time without loading its row."""

        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                "SELECT MIN(next_attempt_at) FROM webhook_deliveries WHERE status = 'pending'"
            )
            row = await cursor.fetchone()
        return None if row is None else parse_dt(cast(str | None, row[0]))

    async def oldest_pending_created_at(self) -> datetime | None:
        """Return the oldest pending creation time for age-bound wakeups."""

        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                "SELECT MIN(created_at) FROM webhook_deliveries WHERE status = 'pending'"
            )
            row = await cursor.fetchone()
        return None if row is None else parse_dt(cast(str | None, row[0]))

    async def next_pending_wakeup(
        self,
        *,
        exclude_ids: Collection[str] = (),
    ) -> tuple[datetime | None, datetime | None]:
        """Return earliest pending (due, created) timestamps excluding in-flight IDs."""

        excluded_list = sorted(set(exclude_ids)) if exclude_ids else []
        async with get_db("jobs.db", readonly=True) as db:
            if not excluded_list:
                cursor = await db.execute(
                    """SELECT
                           (SELECT MIN(next_attempt_at)
                            FROM webhook_deliveries WHERE status = 'pending'),
                           (SELECT MIN(created_at)
                            FROM webhook_deliveries WHERE status = 'pending')"""
                )
                row = await cursor.fetchone()
                if row is None:
                    return None, None
                return (
                    parse_dt(cast(str | None, row[0])),
                    parse_dt(cast(str | None, row[1])),
                )
            if len(excluded_list) <= _MAX_SQL_EXCLUDE_IDS // 2:
                placeholders = ",".join("?" for _ in excluded_list)
                cursor = await db.execute(
                    f"""SELECT
                            (SELECT next_attempt_at FROM webhook_deliveries
                             WHERE status = 'pending'
                               AND delivery_id NOT IN ({placeholders})
                             ORDER BY next_attempt_at ASC LIMIT 1),
                            (SELECT created_at FROM webhook_deliveries
                             WHERE status = 'pending'
                               AND delivery_id NOT IN ({placeholders})
                             ORDER BY created_at ASC LIMIT 1)""",
                    (*excluded_list, *excluded_list),
                )
                row = await cursor.fetchone()
                if row is None:
                    return None, None
                return (
                    parse_dt(cast(str | None, row[0])),
                    parse_dt(cast(str | None, row[1])),
                )
            excluded_set = set(excluded_list)
            fetch_limit = len(excluded_set) + 1
            due_cursor = await db.execute(
                """SELECT delivery_id, next_attempt_at FROM webhook_deliveries
                   WHERE status = 'pending'
                   ORDER BY next_attempt_at ASC LIMIT ?""",
                (fetch_limit,),
            )
            earliest_due: datetime | None = None
            for due_row in await due_cursor.fetchall():
                if str(due_row[0]) not in excluded_set:
                    earliest_due = parse_dt(cast(str | None, due_row[1]))
                    break
            created_cursor = await db.execute(
                """SELECT delivery_id, created_at FROM webhook_deliveries
                   WHERE status = 'pending'
                   ORDER BY created_at ASC LIMIT ?""",
                (fetch_limit,),
            )
            earliest_created: datetime | None = None
            for created_row in await created_cursor.fetchall():
                if str(created_row[0]) not in excluded_set:
                    earliest_created = parse_dt(cast(str | None, created_row[1]))
                    break
            return earliest_due, earliest_created

    async def summarize(self, *, now: datetime | None = None) -> WebhookOutboxSummary:
        """Return status counts, oldest pending age, and pending attempt range."""

        observed_at = now or utc_now()
        async with get_db("jobs.db", readonly=True) as db:
            cursor = await db.execute(
                """SELECT
                       (SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'pending'),
                       (SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'delivered'),
                       (SELECT COUNT(*) FROM webhook_deliveries WHERE status = 'failed'),
                       MIN(created_at),
                       MIN(attempts),
                       MAX(attempts),
                       SUM(attempts)
                   FROM webhook_deliveries
                   WHERE status = 'pending'"""
            )
            row = await cursor.fetchone()
        assert row is not None
        oldest = parse_dt(cast(str | None, row[3]))
        oldest_age = (
            None
            if oldest is None
            else max(0.0, (_as_utc(observed_at) - _as_utc(oldest)).total_seconds())
        )
        return WebhookOutboxSummary(
            pending=int(row[0] or 0),
            delivered=int(row[1] or 0),
            failed=int(row[2] or 0),
            oldest_pending_age_seconds=oldest_age,
            pending_attempts_min=None if row[4] is None else int(row[4]),
            pending_attempts_max=None if row[5] is None else int(row[5]),
            pending_attempts_total=int(row[6] or 0),
        )

    async def begin_attempt(
        self,
        delivery_id: str,
        *,
        expected_attempts: int,
        attempted_at: datetime,
    ) -> WebhookDelivery | None:
        """Durably reserve one attempt with a pending-state compare-and-set."""

        async with (
            get_db("jobs.db") as db,
            db_transaction(db, immediate=True),
        ):
            cursor = await db.execute(
                """UPDATE webhook_deliveries
                       SET attempts = attempts + 1,
                           last_attempt_at = ?,
                           updated_at = ?
                       WHERE delivery_id = ?
                         AND status = 'pending'
                         AND attempts = ?""",
                (
                    fmt_dt(attempted_at),
                    fmt_dt(attempted_at),
                    delivery_id,
                    expected_attempts,
                ),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None
            cursor = await db.execute(
                f"SELECT {', '.join(WEBHOOK_DELIVERY_COLUMNS)} "
                "FROM webhook_deliveries WHERE delivery_id = ?",
                (delivery_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        decoded = _decode_webhook_delivery(cast(Mapping[str, Any], row))
        if decoded.delivery is not None:
            return decoded.delivery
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

        decoded = WebhookDecodeResult(None, delivery_id, decode_error_type)
        async with get_db("jobs.db") as db, db_transaction(db):
            transitioned = await self._quarantine_malformed_row(
                db,
                decoded,
                failed_at=failed_at,
            )
        return transitioned

    async def mark_delivered(
        self,
        delivery_id: str,
        *,
        delivered_at: datetime,
        expected_attempts: int | None = None,
        attempts: int = 1,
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
        if expected_attempts is None:
            assignments.extend(["attempts = attempts + ?", "last_attempt_at = ?"])
            params.extend([attempts, fmt_dt(delivered_at)])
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
        expected_attempts: int | None = None,
        attempts: int = 1,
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
        if expected_attempts is None:
            assignments.extend(["attempts = attempts + ?", "last_attempt_at = ?"])
            params.extend([attempts, fmt_dt(attempted_at)])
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
        expected_attempts: int | None = None,
        attempts: int = 0,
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
        if expected_attempts is None and attempts:
            assignments.extend(["attempts = attempts + ?", "last_attempt_at = ?"])
            params.extend([attempts, fmt_dt(failed_at)])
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
        scrubbed_text = fmt_dt(scrubbed_at)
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
            rows = await cursor.fetchall()
            delivered_count = 0
            failed_count = 0
            all_ids: list[str] = []
            for row in rows:
                all_ids.append(str(row["delivery_id"]))
                if row["status"] == WebhookDeliveryStatus.delivered.value:
                    delivered_count += 1
                else:
                    failed_count += 1
            for start in range(0, len(all_ids), _MAX_SQL_EXCLUDE_IDS):
                chunk = all_ids[start : start + _MAX_SQL_EXCLUDE_IDS]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(
                    f"""UPDATE webhook_deliveries
                            SET url = '',
                                headers_json = '{{}}',
                                timeout_seconds = 0,
                                payload_json = '{{}}',
                                last_error = NULL,
                                scrubbed_at = ?,
                                updated_at = ?
                            WHERE delivery_id IN ({placeholders})
                              AND status IN ('delivered', 'failed')
                              AND scrubbed_at IS NULL""",
                    (scrubbed_text, scrubbed_text, *chunk),
                )
        return WebhookRetentionSummary(
            delivered_scrubbed=delivered_count,
            failed_scrubbed=failed_count,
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

    async def _fetch_headers(
        self,
        *,
        where_clause: str,
        order_by: str,
        params: Sequence[object],
        limit: int,
        exclude_ids: Collection[str],
    ) -> list[WebhookDeliveryHeader]:
        excluded_list = sorted(set(exclude_ids)) if exclude_ids else []
        excluded_set: set[str] = set()
        sql_where = where_clause
        base_params: tuple[object, ...] = tuple(params)
        if excluded_list and len(excluded_list) <= _MAX_SQL_EXCLUDE_IDS:
            placeholders = ",".join("?" for _ in excluded_list)
            sql_where = f"{where_clause} AND delivery_id NOT IN ({placeholders})"
            base_params = (*base_params, *excluded_list)
        elif excluded_list:
            excluded_set = set(excluded_list)

        sql = (
            f"SELECT {', '.join(WEBHOOK_HEADER_COLUMNS)} "
            f"FROM webhook_deliveries WHERE {sql_where} ORDER BY {order_by} "
            "LIMIT ? OFFSET ?"
        )
        headers: list[WebhookDeliveryHeader] = []
        inspected = 0
        inspection_limit = limit * 2
        offset = 0
        while len(headers) < limit:
            remaining_inspections = inspection_limit - inspected
            if remaining_inspections <= 0:
                break
            fetch_limit = min(limit - len(headers), remaining_inspections)
            if excluded_set:
                fetch_limit += len(excluded_set)
            async with get_db("jobs.db", readonly=True) as db:
                cursor = await db.execute(sql, (*base_params, fetch_limit, offset))
                rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
            if not rows:
                break
            malformed: list[_WebhookHeaderDecodeResult] = []
            for row in rows:
                raw_id = _row_value(row, "delivery_id")
                if excluded_set and raw_id is not None and str(raw_id) in excluded_set:
                    offset += 1
                    continue
                inspected += 1
                decoded = _decode_webhook_header(row)
                if decoded.header is not None:
                    headers.append(decoded.header)
                    offset += 1
                    if len(headers) >= limit:
                        break
                else:
                    malformed.append(decoded)
            if not malformed:
                break
            failed_at = utc_now()
            for bad in malformed:
                if bad.delivery_id is not None:
                    await self.quarantine_malformed_delivery(
                        bad.delivery_id,
                        failed_at=failed_at,
                        decode_error_type=bad.error_type or "UnknownDecodeError",
                    )
        return headers

    async def _fetch_deliveries(
        self,
        sql: str,
        params: Sequence[object] = (),
        *,
        limit: int | None = None,
    ) -> list[WebhookDelivery]:
        deliveries: list[WebhookDelivery] = []
        inspected = 0
        inspection_limit = None if limit is None else limit * 2
        while limit is None or len(deliveries) < limit:
            query = sql
            query_params: tuple[object, ...] = tuple(params)
            if limit is not None:
                assert inspection_limit is not None
                remaining_inspections = inspection_limit - inspected
                if remaining_inspections <= 0:
                    break
                fetch_limit = min(limit - len(deliveries), remaining_inspections)
                query += " LIMIT ? OFFSET ?"
                query_params += (fetch_limit, len(deliveries))
            async with get_db("jobs.db", readonly=True) as db:
                cursor = await db.execute(query, query_params)
                rows = cast(list[Mapping[str, Any]], await cursor.fetchall())
            if not rows:
                break
            inspected += len(rows)
            malformed: list[WebhookDecodeResult] = []
            for row in rows:
                decoded = _decode_webhook_delivery(row)
                if decoded.delivery is not None:
                    deliveries.append(decoded.delivery)
                else:
                    malformed.append(decoded)
            if malformed:
                failed_at = utc_now()
                for bad in malformed:
                    if bad.delivery_id is not None:
                        await self.quarantine_malformed_delivery(
                            bad.delivery_id,
                            failed_at=failed_at,
                            decode_error_type=bad.error_type or "UnknownDecodeError",
                        )
            if limit is None or not malformed:
                break
        return deliveries

    @staticmethod
    async def _quarantine_malformed_row(
        db: aiosqlite.Connection,
        decoded: WebhookDecodeResult,
        *,
        failed_at: datetime,
    ) -> bool:
        if decoded.delivery_id is None:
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
                decoded.delivery_id,
            ),
        )
        transitioned = cursor.rowcount == 1
        if transitioned:
            logger.error(
                "Webhook delivery quarantined delivery_id=%r "
                "decode_error_type=%s reason_code=decode_failure "
                "recovery_action=scrub_terminal_corrupt_row",
                decoded.delivery_id,
                decoded.error_type or "UnknownDecodeError",
            )
        return transitioned

    async def _pending_update(
        self,
        delivery_id: str,
        *,
        assignments: list[str],
        params: list[object],
        expected_attempts: int | None,
    ) -> bool:
        where = "delivery_id = ? AND status = 'pending'"
        params.append(delivery_id)
        if expected_attempts is not None:
            where += " AND attempts = ?"
            params.append(expected_attempts)
        return await self._execute_update(
            f"UPDATE webhook_deliveries SET {', '.join(assignments)} WHERE {where}",
            params,
        )

    async def _execute_update(
        self,
        sql: str,
        params: Sequence[object],
    ) -> bool:
        async with get_db("jobs.db") as db, db_transaction(db):
            cursor = await db.execute(sql, params)
        return cursor.rowcount == 1
