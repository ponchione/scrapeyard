"""Tests for SQLiteErrorStore insert and filtered queries."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from scrapeyard.engine.scraper import TargetResult, TargetStatus
from scrapeyard.models.job import (
    ActionTaken,
    BudgetErrorDetails,
    ErrorFilters,
    ErrorRecord,
    ErrorType,
)
from scrapeyard.queue.error_records import build_target_result_error_records
from scrapeyard.storage.database import get_db, init_db
from scrapeyard.storage.error_store import SQLiteErrorStore


@pytest.fixture()
async def store(tmp_path):
    await init_db(str(tmp_path / "db"))
    return SQLiteErrorStore()


def _make_error(**overrides: Any) -> ErrorRecord:
    defaults: dict[str, Any] = {
        "job_id": "j-1",
        "run_id": "run-1",
        "project": "acme",
        "target_url": "https://example.com",
        "attempt": 1,
        "timestamp": datetime(2026, 3, 1, 12, 0, 0),
        "error_type": ErrorType.http_error,
        "http_status": 503,
        "fetcher_used": "httpx",
        "error_message": "HTTP 503",
        "selectors_matched": {"h1": 1},
        "action_taken": ActionTaken.retry,
    }
    defaults.update(overrides)
    return ErrorRecord.model_validate(defaults)


async def test_log_and_query_all(store):
    err = _make_error()
    await store.log_error(err)

    results = await store.query_errors(ErrorFilters())
    assert len(results) == 1
    r = results[0]
    assert r.job_id == "j-1"
    assert r.project == "acme"
    assert r.error_type == ErrorType.http_error
    assert r.http_status == 503
    assert r.error_message == "HTTP 503"
    assert r.selectors_matched == {"h1": 1}
    assert r.action_taken == ActionTaken.retry
    assert r.resolved is False


async def test_log_error_null_optionals(store):
    err = _make_error(http_status=None, error_message=None, selectors_matched=None)
    await store.log_error(err)

    results = await store.query_errors(ErrorFilters())
    assert len(results) == 1
    assert results[0].http_status is None
    assert results[0].error_message is None
    assert results[0].selectors_matched is None


async def test_budget_error_details_round_trip_as_structured_data(store):
    details = BudgetErrorDetails(
        limit_name="extracted_records",
        configured_limit=100,
        observed_amount=101,
    )
    await store.log_error(
        _make_error(
            error_type=ErrorType.budget_exceeded,
            http_status=None,
            fetcher_used="service_budget",
            selectors_matched=None,
            budget=details,
            action_taken=ActionTaken.fail,
        )
    )

    results = await store.query_errors(ErrorFilters(error_type=ErrorType.budget_exceeded))

    assert len(results) == 1
    assert results[0].budget == details
    assert results[0].selectors_matched is None


async def test_query_errors_ignores_malformed_selectors_matched_json(store):
    async with get_db("errors.db") as db:
        await db.execute(
            """INSERT INTO errors
               (job_id, run_id, project, target_url, attempt,
                timestamp, error_type, http_status, fetcher_used,
                error_message, selectors_matched, action_taken, resolved)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "j-1",
                "run-1",
                "acme",
                "https://example.com",
                1,
                "2026-03-01T12:00:00",
                ErrorType.http_error.value,
                503,
                "httpx",
                "HTTP 503",
                "{bad json",
                ActionTaken.retry.value,
                0,
            ),
        )
        await db.commit()

    results = await store.query_errors(ErrorFilters())

    assert len(results) == 1
    assert results[0].selectors_matched is None


async def test_log_errors_batches_multiple_records(store):
    await store.log_errors(
        [
            _make_error(job_id="j-1", error_message="first"),
            _make_error(job_id="j-2", error_message="second"),
        ]
    )

    results = await store.query_errors(ErrorFilters())
    assert len(results) == 2
    assert {result.job_id for result in results} == {"j-1", "j-2"}
    assert {result.error_message for result in results} == {"first", "second"}


async def test_query_errors_filters_and_empty_results(store):
    await store.log_errors(
        [
            _make_error(
                project="acme",
                job_id="j-1",
                error_type=ErrorType.http_error,
                timestamp=datetime(2026, 1, 1),
            ),
            _make_error(
                project="acme",
                job_id="j-1",
                error_type=ErrorType.timeout,
                timestamp=datetime(2026, 6, 1),
            ),
            _make_error(
                project="acme",
                job_id="j-2",
                error_type=ErrorType.http_error,
                timestamp=datetime(2026, 6, 2),
            ),
            _make_error(
                project="other",
                job_id="j-3",
                error_type=ErrorType.http_error,
                timestamp=datetime(2026, 6, 3),
            ),
        ]
    )

    by_project = await store.query_errors(ErrorFilters(project="acme"))
    assert {r.job_id for r in by_project} == {"j-1", "j-2"}

    by_job = await store.query_errors(ErrorFilters(job_id="j-2"))
    assert [r.job_id for r in by_job] == ["j-2"]

    by_since = await store.query_errors(ErrorFilters(since=datetime(2026, 3, 1)))
    assert len(by_since) == 3
    assert all(r.timestamp >= datetime(2026, 3, 1) for r in by_since)

    by_type = await store.query_errors(ErrorFilters(error_type=ErrorType.timeout))
    assert len(by_type) == 1 and by_type[0].error_type == ErrorType.timeout

    combined = await store.query_errors(
        ErrorFilters(project="acme", job_id="j-1", error_type=ErrorType.http_error)
    )
    assert len(combined) == 1
    assert combined[0].job_id == "j-1" and combined[0].error_type == ErrorType.http_error

    assert await store.query_errors(ErrorFilters(project="nonexistent")) == []


async def test_query_errors_orders_newest_first_and_paginates(store):
    await store.log_errors(
        [
            _make_error(job_id="j-0", timestamp=datetime(2026, 3, 1, 8, 0, 0)),
            _make_error(job_id="j-2", timestamp=datetime(2026, 3, 1, 10, 0, 0)),
            _make_error(job_id="j-1", timestamp=datetime(2026, 3, 1, 9, 0, 0)),
            _make_error(job_id="j-4", timestamp=datetime(2026, 3, 1, 12, 0, 0)),
            _make_error(job_id="j-3", timestamp=datetime(2026, 3, 1, 11, 0, 0)),
        ]
    )

    all_rows = await store.query_errors(ErrorFilters())
    assert [r.job_id for r in all_rows] == ["j-4", "j-3", "j-2", "j-1", "j-0"]

    bounded = await store.query_errors(ErrorFilters(), limit=2, offset=1)
    assert [r.job_id for r in bounded] == ["j-3", "j-2"]

    offset_only = await store.query_errors(ErrorFilters(), limit=None, offset=2)
    assert [r.job_id for r in offset_only] == ["j-2", "j-1", "j-0"]


@pytest.mark.parametrize(
    ("combine_errors", "expected"),
    [
        (True, ["timeout; proxy refused"]),
        (False, ["timeout", "proxy refused"]),
    ],
)
def test_build_target_result_error_records(combine_errors: bool, expected: list[str]) -> None:
    records = build_target_result_error_records(
        job_id="job-1",
        run_id="run-1",
        project="test",
        target_url="https://example.com",
        attempt=2,
        fetcher_used="basic",
        action=ActionTaken.fail,
        result=TargetResult(
            url="https://example.com",
            status=TargetStatus.failed,
            errors=["timeout", "proxy refused"],
        ),
        combine_errors=combine_errors,
    )
    assert [record.error_message for record in records] == expected
