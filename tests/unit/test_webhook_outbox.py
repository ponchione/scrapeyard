"""Unit tests for the durable webhook outbox store."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from scrapeyard.storage.database import close_db, get_db, init_db
from scrapeyard.storage.webhook_outbox import (
    SQLiteWebhookOutboxStore,
    WebhookDeliveryStatus,
    WebhookFailureReason,
)
from tests.factories import (
    fetch_webhook_delivery,
    make_delivery_create,
    seed_webhook_delivery,
)

NOW = datetime(2026, 4, 24, 12, 0, tzinfo=timezone.utc)
_FAR_FUTURE = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
_delivery = make_delivery_create


@pytest.fixture
async def outbox_store(tmp_path):
    await init_db(str(tmp_path / "db"))
    try:
        yield SQLiteWebhookOutboxStore()
    finally:
        await close_db()


async def test_enqueue_delivery_and_list_pending(outbox_store):
    await seed_webhook_delivery(
        _delivery("due", next_attempt_at=NOW - timedelta(seconds=1)), now=NOW
    )
    await seed_webhook_delivery(
        _delivery("future", next_attempt_at=NOW + timedelta(minutes=5)), now=NOW
    )

    headers = await outbox_store.list_due_pending_headers(now=_FAR_FUTURE, limit=10)
    due = await fetch_webhook_delivery("due")

    assert [header.delivery_id for header in headers] == ["due", "future"]
    assert due is not None
    assert due.status is WebhookDeliveryStatus.pending
    assert due.job_id == "job-1"
    assert due.run_id == "run-1"
    assert due.event == "job.complete"
    assert due.url == "https://hooks.example.com/scrapeyard"
    assert due.headers == {"X-Test": "yes"}
    assert due.timeout_seconds == 7.0
    assert due.payload["delivery_id"] == "due"


async def test_mark_delivered_records_success_and_attempt_count(outbox_store):
    attempted_at = NOW + timedelta(seconds=1)
    delivered_at = NOW + timedelta(seconds=3)
    await seed_webhook_delivery(_delivery(), now=NOW)
    await outbox_store.begin_attempt("delivery-1", expected_attempts=0, attempted_at=attempted_at)

    await outbox_store.mark_delivered("delivery-1", delivered_at=delivered_at, expected_attempts=1)

    delivery = await fetch_webhook_delivery("delivery-1")
    assert delivery is not None
    assert delivery.status is WebhookDeliveryStatus.delivered
    assert delivery.attempts == 1
    assert delivery.delivered_at == delivered_at
    assert delivery.last_attempt_at == attempted_at
    assert delivery.last_error is None


async def test_mark_retryable_failure_keeps_delivery_pending_with_backoff(outbox_store):
    attempted_at = NOW + timedelta(seconds=1)
    next_attempt_at = NOW + timedelta(minutes=1)
    await seed_webhook_delivery(_delivery(), now=NOW)
    await outbox_store.begin_attempt("delivery-1", expected_attempts=0, attempted_at=attempted_at)

    await outbox_store.mark_retryable_failure(
        "delivery-1",
        attempted_at=attempted_at,
        next_attempt_at=next_attempt_at,
        last_error="timeout",
        expected_attempts=1,
    )

    delivery = await fetch_webhook_delivery("delivery-1")
    assert delivery is not None
    assert delivery.status is WebhookDeliveryStatus.pending
    assert delivery.attempts == 1
    assert delivery.last_attempt_at == attempted_at
    assert delivery.next_attempt_at == next_attempt_at
    assert delivery.last_error == "timeout"
    assert delivery.delivered_at is None


async def test_mark_failed_is_inspectable_and_not_due(outbox_store):
    await seed_webhook_delivery(_delivery(), now=NOW)

    await outbox_store.mark_failed(
        "delivery-1",
        failed_at=NOW + timedelta(seconds=1),
        reason=WebhookFailureReason.non_retryable_failure,
        expected_attempts=0,
        last_error="HTTP 404",
    )

    delivery = await fetch_webhook_delivery("delivery-1")
    assert delivery is not None
    assert delivery.status is WebhookDeliveryStatus.failed
    assert delivery.last_error == "HTTP 404"
    assert await outbox_store.list_due_pending_headers(now=_FAR_FUTURE, limit=10) == []


async def test_duplicate_enqueue_does_not_reset_terminal_delivery(outbox_store):
    delivery = _delivery()
    await seed_webhook_delivery(delivery, now=NOW)
    await outbox_store.begin_attempt(
        delivery.delivery_id, expected_attempts=0, attempted_at=NOW
    )
    await outbox_store.mark_delivered(
        delivery.delivery_id,
        delivered_at=NOW + timedelta(seconds=1),
        expected_attempts=1,
    )

    await seed_webhook_delivery(delivery, now=NOW + timedelta(minutes=1))

    persisted = await fetch_webhook_delivery(delivery.delivery_id)
    assert persisted is not None
    assert persisted.status is WebhookDeliveryStatus.delivered
    assert persisted.attempts == 1
    assert persisted.delivered_at == NOW + timedelta(seconds=1)


async def test_delivery_survives_close_and_reopen_cycle(outbox_store, tmp_path):
    del outbox_store
    await seed_webhook_delivery(_delivery(), now=NOW)

    await close_db()
    await init_db(str(tmp_path / "db"))

    restored = await fetch_webhook_delivery("delivery-1")
    assert restored is not None
    assert restored.delivery_id == "delivery-1"
    assert restored.payload["job_id"] == "job-1"
    assert restored.status is WebhookDeliveryStatus.pending


async def _assert_quarantined(delivery_id: str) -> None:
    quarantined = await fetch_webhook_delivery(delivery_id)
    assert quarantined is not None
    assert quarantined.status is WebhookDeliveryStatus.failed
    assert quarantined.failure_reason is WebhookFailureReason.decode_failure
    assert quarantined.scrubbed_at is not None
    assert quarantined.url == ""
    assert quarantined.headers == {}
    assert quarantined.payload == {}


@pytest.mark.parametrize(
    ("delivery_id", "column", "bad_value"),
    [
        ("bad-json", "payload_json", "sensitive malformed payload"),
        ("bad-headers", "headers_json", "[]"),
    ],
)
async def test_begin_attempt_quarantines_malformed_encrypted_body_rows(
    outbox_store,
    caplog,
    delivery_id: str,
    column: str,
    bad_value: str,
):
    await seed_webhook_delivery(_delivery(delivery_id), now=NOW)
    async with get_db("jobs.db") as db:
        await db.execute(
            f"UPDATE webhook_deliveries SET {column} = ? WHERE delivery_id = ?",
            (bad_value, delivery_id),
        )
        await db.commit()

    reserved = await outbox_store.begin_attempt(
        delivery_id,
        expected_attempts=0,
        attempted_at=NOW + timedelta(seconds=1),
    )

    assert reserved is None
    assert delivery_id in caplog.text
    assert "sensitive malformed payload" not in caplog.text
    await _assert_quarantined(delivery_id)


async def test_due_query_is_bounded_and_excludes_future_rows(outbox_store):
    for delivery_id, delta in (("due-2", -1), ("due-1", -2), ("future", 1)):
        await seed_webhook_delivery(
            _delivery(delivery_id, next_attempt_at=NOW + timedelta(seconds=delta)), now=NOW
        )

    due = await outbox_store.list_due_pending_headers(now=NOW, limit=1)

    assert [row.delivery_id for row in due] == ["due-1"]
    assert await outbox_store.next_pending_wakeup() == NOW - timedelta(seconds=2)


async def test_malformed_header_rows_filling_batch_are_scrubbed_without_starving_valid_due_row(
    outbox_store,
    caplog,
):
    for delivery_id, delta in (("bad-1", -3), ("bad-2", -2), ("good", -1)):
        await seed_webhook_delivery(
            _delivery(delivery_id, next_attempt_at=NOW + timedelta(seconds=delta)), now=NOW
        )
    async with get_db("jobs.db") as db:
        await db.execute(
            "UPDATE webhook_deliveries SET created_at = 'not-a-timestamp', payload_json = ? "
            "WHERE delivery_id IN ('bad-1', 'bad-2')",
            ("sensitive malformed payload",),
        )
        await db.commit()

    # The dispatcher asks again while a row is due, so the next batch has it.
    assert await outbox_store.list_due_pending_headers(now=NOW, limit=2) == []
    due = await outbox_store.list_due_pending_headers(now=NOW, limit=2)

    assert [header.delivery_id for header in due] == ["good"]
    assert await outbox_store.next_pending_wakeup() == NOW - timedelta(seconds=1)
    for delivery_id in ("bad-1", "bad-2"):
        await _assert_quarantined(delivery_id)
    async with get_db("jobs.db") as db:
        cursor = await db.execute(
            "SELECT url, headers_json, payload_json, last_error, scrubbed_at "
            "FROM webhook_deliveries WHERE delivery_id = 'bad-1'"
        )
        raw = await cursor.fetchone()
    assert tuple(raw[:4]) == ("", "{}", "{}", None)
    assert raw[4] is not None
    assert "sensitive malformed payload" not in caplog.text


async def test_malformed_exhausted_row_is_quarantined_and_transition_is_idempotent(
    outbox_store,
):
    await seed_webhook_delivery(_delivery("bad-exhausted"), now=NOW - timedelta(days=2))
    async with get_db("jobs.db") as db:
        await db.execute(
            "UPDATE webhook_deliveries SET created_at = 'not-a-timestamp', attempts = 5 "
            "WHERE delivery_id = 'bad-exhausted'"
        )
        await db.commit()

    assert await outbox_store.list_due_pending_headers(now=_FAR_FUTURE, limit=1) == []
    assert not await outbox_store.quarantine_malformed_delivery(
        "bad-exhausted",
        failed_at=NOW,
        decode_error_type="ValueError",
    )
    await _assert_quarantined("bad-exhausted")


async def test_begin_attempt_is_compare_and_set_and_survives_reopen(outbox_store, tmp_path):
    await seed_webhook_delivery(_delivery(), now=NOW)

    reserved = await outbox_store.begin_attempt(
        "delivery-1",
        expected_attempts=0,
        attempted_at=NOW + timedelta(seconds=1),
    )
    duplicate = await outbox_store.begin_attempt(
        "delivery-1",
        expected_attempts=0,
        attempted_at=NOW + timedelta(seconds=1),
    )
    await close_db()
    await init_db(str(tmp_path / "db"))
    restored = await fetch_webhook_delivery("delivery-1")

    assert reserved is not None and reserved.attempts == 1
    assert duplicate is None
    assert restored is not None and restored.attempts == 1
    assert restored.status is WebhookDeliveryStatus.pending


@pytest.mark.parametrize("operation", ["begin_attempt", "mark_failed"])
@pytest.mark.parametrize("fault", ["commit_error", "cancelled"])
async def test_outbox_write_rolls_back_on_fault(
    outbox_store,
    monkeypatch,
    operation: str,
    fault: str,
):
    await seed_webhook_delivery(_delivery(), now=NOW)
    async with get_db("jobs.db") as db:
        pass

    if fault == "commit_error":
        original = db.commit

        async def _fail_commit() -> None:
            raise OSError("commit failed")

        monkeypatch.setattr(db, "commit", _fail_commit)
        expected_exc: type[BaseException] = OSError
        restore_attr = "commit"
    else:
        original = db.execute

        async def _cancel_after_dml(sql, parameters=None):
            cursor = await original(sql, parameters)
            if sql.lstrip().startswith("UPDATE webhook_deliveries"):
                raise asyncio.CancelledError
            return cursor

        monkeypatch.setattr(db, "execute", _cancel_after_dml)
        expected_exc = asyncio.CancelledError
        restore_attr = "execute"

    with pytest.raises(expected_exc):
        if operation == "begin_attempt":
            await outbox_store.begin_attempt(
                "delivery-1",
                expected_attempts=0,
                attempted_at=NOW + timedelta(seconds=1),
            )
        else:
            await outbox_store.mark_failed(
                "delivery-1",
                failed_at=NOW + timedelta(seconds=1),
                reason=WebhookFailureReason.non_retryable_failure,
                expected_attempts=0,
                last_error="failure",
            )

    assert db.in_transaction is False
    monkeypatch.setattr(db, restore_attr, original)
    persisted = await fetch_webhook_delivery("delivery-1")
    assert persisted is not None
    assert persisted.status is WebhookDeliveryStatus.pending
    assert persisted.attempts == 0


async def test_terminal_transitions_cannot_return_to_pending(outbox_store):
    await seed_webhook_delivery(_delivery(), now=NOW)
    assert await outbox_store.mark_delivered(
        "delivery-1",
        delivered_at=NOW + timedelta(seconds=1),
        expected_attempts=0,
    )

    assert not await outbox_store.mark_retryable_failure(
        "delivery-1",
        attempted_at=NOW + timedelta(seconds=2),
        next_attempt_at=NOW + timedelta(seconds=3),
        last_error="timeout",
        expected_attempts=0,
    )
    assert not await outbox_store.mark_failed(
        "delivery-1",
        failed_at=NOW + timedelta(seconds=2),
        reason=WebhookFailureReason.non_retryable_failure,
        expected_attempts=0,
        last_error="should not replace delivered state",
    )
    persisted = await fetch_webhook_delivery("delivery-1")
    assert persisted is not None
    assert persisted.status is WebhookDeliveryStatus.delivered


async def test_outbox_summary_counts_oldest_age_and_attempt_distribution(outbox_store):
    await seed_webhook_delivery(_delivery("pending-old"), now=NOW - timedelta(seconds=30))
    await seed_webhook_delivery(_delivery("pending-new"), now=NOW - timedelta(seconds=10))
    await outbox_store.begin_attempt(
        "pending-new",
        expected_attempts=0,
        attempted_at=NOW - timedelta(seconds=5),
    )
    await seed_webhook_delivery(_delivery("delivered"), now=NOW)
    await outbox_store.mark_delivered("delivered", delivered_at=NOW, expected_attempts=0)
    await seed_webhook_delivery(_delivery("failed"), now=NOW)
    await outbox_store.mark_failed(
        "failed",
        failed_at=NOW,
        last_error="HTTP 404",
        reason=WebhookFailureReason.permanent_http_response,
        expected_attempts=0,
    )

    summary = await outbox_store.summarize(now=NOW)

    assert summary.pending == 2
    assert summary.delivered == 1
    assert summary.failed == 1
    assert summary.oldest_pending_age_seconds == 30
    assert summary.pending_attempts_min == 0
    assert summary.pending_attempts_max == 1
    assert summary.pending_attempts_total == 1


async def test_terminal_retention_scrubs_secrets_but_keeps_tombstones(outbox_store):
    for delivery_id in ("delivered", "failed", "pending"):
        await seed_webhook_delivery(_delivery(delivery_id), now=NOW)
    await outbox_store.mark_delivered("delivered", delivered_at=NOW + timedelta(seconds=1), expected_attempts=0)
    await outbox_store.mark_failed(
        "failed",
        failed_at=NOW + timedelta(seconds=1),
        last_error="HTTP 400 with sensitive context",
        reason=WebhookFailureReason.permanent_http_response,
        expected_attempts=0,
    )

    before_retention = await outbox_store.scrub_terminal_deliveries(
        delivered_before=NOW,
        failed_before=NOW,
        scrubbed_at=NOW + timedelta(seconds=2),
        limit=10,
    )
    inspectable_failed = await fetch_webhook_delivery("failed")
    assert before_retention.delivered_scrubbed == 0
    assert before_retention.failed_scrubbed == 0
    assert inspectable_failed is not None
    assert inspectable_failed.last_error == "HTTP 400 with sensitive context"
    assert inspectable_failed.headers == {"X-Test": "yes"}

    backlog = await outbox_store.summarize_cleanup_backlog(
        delivered_before=NOW + timedelta(seconds=2),
        failed_before=NOW + timedelta(seconds=2),
    )
    assert backlog["terminal_webhooks"].eligible_count == 2
    assert backlog["terminal_webhooks"].oldest_eligible_at == NOW + timedelta(seconds=1)

    summary = await outbox_store.scrub_terminal_deliveries(
        delivered_before=NOW + timedelta(seconds=2),
        failed_before=NOW + timedelta(seconds=2),
        scrubbed_at=NOW + timedelta(seconds=3),
        limit=10,
    )
    delivered = await fetch_webhook_delivery("delivered")
    failed = await fetch_webhook_delivery("failed")
    pending = await fetch_webhook_delivery("pending")

    assert summary.delivered_scrubbed == 1
    assert summary.failed_scrubbed == 1
    assert delivered is not None and delivered.scrubbed_at is not None
    assert failed is not None and failed.scrubbed_at is not None
    for terminal in (delivered, failed):
        assert terminal.url == ""
        assert terminal.headers == {}
        assert terminal.payload == {}
        assert terminal.timeout_seconds == 0
        assert terminal.last_error is None
        assert terminal.delivery_id in {"delivered", "failed"}
    assert failed.failure_reason is WebhookFailureReason.permanent_http_response
    assert pending is not None and pending.scrubbed_at is None
    assert pending.url == "https://hooks.example.com/scrapeyard"
    remaining = await outbox_store.list_due_pending_headers(now=_FAR_FUTURE, limit=10)
    assert [row.delivery_id for row in remaining] == ["pending"]

    repeated = await outbox_store.scrub_terminal_deliveries(
        delivered_before=NOW + timedelta(days=1),
        failed_before=NOW + timedelta(days=1),
        scrubbed_at=NOW + timedelta(days=1),
        limit=10,
    )
    assert repeated.delivered_scrubbed == 0
    assert repeated.failed_scrubbed == 0
