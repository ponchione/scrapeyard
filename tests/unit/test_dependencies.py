import logging
from unittest.mock import AsyncMock

import aiosqlite
import httpx

import scrapeyard.api.dependencies as dependencies_mod
from scrapeyard.api.dependencies import (
    get_circuit_breaker,
    get_error_store,
    get_job_store,
    get_result_store,
    get_scheduler,
    get_webhook_dispatcher,
    get_webhook_outbox_store,
    get_worker_pool,
    init_rate_limiter,
    reset_cached_dependencies,
)
from scrapeyard.common.settings import get_settings
from scrapeyard.storage.database import get_db, init_db
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.types import RunOwnershipError


def test_reset_cached_dependencies_clears_cached_singletons_and_rate_limiter():
    get_job_store()
    get_error_store()
    get_result_store()
    get_circuit_breaker()
    get_webhook_outbox_store()
    get_webhook_dispatcher()
    get_worker_pool()
    get_scheduler()
    init_rate_limiter()

    assert get_job_store.cache_info().currsize == 1
    assert get_webhook_outbox_store.cache_info().currsize == 1
    assert get_scheduler.cache_info().currsize == 1

    reset_cached_dependencies()

    assert get_job_store.cache_info().currsize == 0
    assert get_error_store.cache_info().currsize == 0
    assert get_result_store.cache_info().currsize == 0
    assert get_circuit_breaker.cache_info().currsize == 0
    assert get_webhook_outbox_store.cache_info().currsize == 0
    assert get_webhook_dispatcher.cache_info().currsize == 0
    assert get_worker_pool.cache_info().currsize == 0
    assert get_scheduler.cache_info().currsize == 0


def test_result_store_cache_reset_applies_changed_reconciliation_environment(
    monkeypatch, tmp_path
):
    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setenv("SCRAPEYARD_STORAGE_RESULTS_DIR", str(first))
    get_settings.cache_clear()
    reset_cached_dependencies()
    first_store = get_result_store()

    monkeypatch.setenv("SCRAPEYARD_STORAGE_RESULTS_DIR", str(second))
    get_settings.cache_clear()
    reset_cached_dependencies()
    second_store = get_result_store()

    assert first_store._results_dir == first
    assert second_store._results_dir == second
    assert second_store._active_run_lookup is not None
    assert second_store._max_serialized_result_bytes == 52428800
    assert second_store._max_artifact_tree_bytes == 157286400
    assert second_store._max_artifact_tree_entries == 10000


async def test_orphaned_queue_delivery_for_missing_job_skips_cleanly_without_fetch_or_writes(
    tmp_path, monkeypatch, caplog
):
    db_dir = tmp_path / "db"
    await init_db(str(db_dir))

    async with get_db("jobs.db") as writable_db:
        total_changes_before = writable_db.total_changes

    ownership_errors: list[tuple[str, str]] = []
    real_get_queued_run_config = SQLiteJobStore.get_queued_run_config

    async def spy_get_queued_run_config(self, job_id: str, run_id: str) -> str:
        try:
            return await real_get_queued_run_config(self, job_id, run_id)
        except RunOwnershipError:
            ownership_errors.append((job_id, run_id))
            raise

    monkeypatch.setattr(SQLiteJobStore, "get_queued_run_config", spy_get_queued_run_config)

    scrape_task_mock = AsyncMock()
    fail_owned_run_mock = AsyncMock()
    monkeypatch.setattr(dependencies_mod, "scrape_task", scrape_task_mock)
    monkeypatch.setattr(SQLiteJobStore, "fail_owned_run", fail_owned_run_mock)

    def fail_fetch(*_args, **_kwargs):
        raise AssertionError("Orphaned queue delivery must not issue outbound fetches")

    monkeypatch.setattr(httpx.AsyncClient, "request", fail_fetch)
    monkeypatch.setattr(httpx.Client, "request", fail_fetch)

    caplog.set_level(logging.INFO, logger="scrapeyard.api.dependencies")
    pool = get_worker_pool()

    async with aiosqlite.connect(db_dir / "jobs.db") as observer:
        version_before = (await (await observer.execute("PRAGMA data_version")).fetchone())[0]

        result = await pool._run_job(
            {},
            "missing-job",
            "orphaned-run",
            run_id="orphaned-run",
        )

        version_after = (await (await observer.execute("PRAGMA data_version")).fetchone())[0]

    assert result == {"job_id": "missing-job"}
    assert pool.active_tasks == 0
    assert ownership_errors == [("missing-job", "orphaned-run")]
    assert (
        "Skipping superseded or terminal queue delivery job_id=missing-job run_id=orphaned-run"
        in caplog.text
    )
    scrape_task_mock.assert_not_awaited()
    fail_owned_run_mock.assert_not_awaited()
    assert version_after == version_before

    async with get_db("jobs.db") as writable_db:
        assert writable_db.total_changes == total_changes_before
        for table in ("jobs", "job_runs", "queued_run_snapshots", "webhook_deliveries"):
            count = (await (await writable_db.execute(f"SELECT COUNT(*) FROM {table}")).fetchone())[
                0
            ]
            assert count == 0
    async with get_db("errors.db") as errors_db:
        assert (await (await errors_db.execute("SELECT COUNT(*) FROM errors")).fetchone())[0] == 0
    async with get_db("results_meta.db") as results_db:
        assert (
            await (await results_db.execute("SELECT COUNT(*) FROM results_meta")).fetchone()
        )[0] == 0
