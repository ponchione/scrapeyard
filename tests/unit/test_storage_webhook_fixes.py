"""Regression tests for storage, SQLite, cleanup, and webhook fixes."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import logging
import os
import shutil
import threading
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import scrapeyard.storage as storage_pkg
import scrapeyard.storage.filesystem as filesystem_module
import scrapeyard.storage.job_crud as job_crud_module
import scrapeyard.storage.job_rows as job_rows_module
import scrapeyard.storage.job_store as job_store_module
import scrapeyard.storage.result_store as result_store_module
import scrapeyard.storage.webhook_outbox as webhook_outbox_module
import scrapeyard.webhook.dispatcher as dispatcher_module
from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName
from scrapeyard.common.settings import get_settings
from scrapeyard.common.time import utc_now
from scrapeyard.models.job import ActionTaken, ErrorRecord, ErrorType, Job, JobStatus
from scrapeyard.storage.database import close_db, db_transaction, get_db, init_db
from scrapeyard.storage.error_store import SQLiteErrorStore
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.result_store import LocalResultStore
from scrapeyard.storage.secret_envelope import (
    EncryptionKeyring,
    SecretDecryptionError,
    SecretKeyConfigurationError,
    migrate_persisted_secrets,
)
from scrapeyard.storage.types import (
    IdempotentJobAction,
    ResultMetadata,
    TerminalIntentAction,
)
from scrapeyard.storage.webhook_outbox import (
    SQLiteWebhookOutboxStore,
    WebhookDeliveryStatus,
    WebhookFailureReason,
)
from scrapeyard.webhook.client_pool import WebhookClientPool
from scrapeyard.webhook.dispatcher import HttpWebhookDispatcher
from scrapeyard.webhook.http_delivery import send_webhook_request
from scrapeyard.webhook.outcome import RetryPolicy, persist_attempt_outcome
from scrapeyard.webhook.types import (
    WebhookDispatchReason,
    WebhookDispatchResult,
    WebhookDispatchStatus,
    WebhookRequestConfig,
)
from tests.factories import fetch_webhook_delivery, make_delivery_create, seed_webhook_delivery

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)


def _sample_yaml(name: str = "demo", *, project: str = "acme", pad_bytes: int = 0) -> str:
    padding = "" if pad_bytes <= 0 else f"# {'x' * pad_bytes}\n"
    return (
        f"project: {project}\n"
        f"name: {name}\n"
        f"target:\n"
        f"  url: https://example.com/{name}\n"
        f"  selectors:\n"
        f"    title: h1\n"
        f"{padding}"
    )


def _backdate_tree(path: Path, *, days: int = 2) -> None:
    timestamp = (NOW - timedelta(days=days)).timestamp()
    for root, directories, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            os.utime(Path(root) / name, (timestamp, timestamp), follow_symlinks=False)
        for name in directories:
            os.utime(Path(root) / name, (timestamp, timestamp), follow_symlinks=False)
    os.utime(path, (timestamp, timestamp), follow_symlinks=False)


# --- BUG-1 & get_job_run_state_for_project ---


async def test_bug1_deleting_job_snapshot_never_returns_deleting_run_state(tmp_path):
    await init_db(str(tmp_path / "db"))
    store = SQLiteJobStore()
    cfg = _sample_yaml("del-snap")
    await store.save_job(
        Job(
            job_id="job-del",
            project="acme",
            name="del-snap",
            status=JobStatus.queued,
            config_yaml=cfg,
            current_run_id="run-q",
            updated_at=NOW,
        )
    )
    # Valid while queued and cancelled.
    assert (await store.get_job_run_state("job-del", "run-q")) is not None
    found, state = await store.get_job_run_state_for_project(
        "job-del", "run-q", allowed_projects=frozenset({"acme"})
    )
    assert found is True and state is not None and state["status"] == "queued"

    await store.cancel_job("job-del", NOW + timedelta(seconds=1), expected_run_id="run-q")
    cancelled_state = await store.get_job_run_state("job-del", "run-q")
    assert cancelled_state is not None and cancelled_state["status"] == "cancelled"

    await store.reserve_job_deletion(
        "job-del", delete_results=True, requested_at=NOW + timedelta(seconds=2)
    )
    # Snapshot-only fallback must NOT surface status="deleting".
    assert await store.get_job_run_state("job-del", "run-q") is None
    found, state = await store.get_job_run_state_for_project(
        "job-del", "run-q", allowed_projects=frozenset({"acme"})
    )
    assert found is True and state is None

    # Missing job and unauthorized project return (False, None).
    assert await store.get_job_run_state_for_project(
        "job-del", "run-q", allowed_projects=frozenset({"other"})
    ) == (False, None)
    assert await store.get_job_run_state_for_project(
        "missing-job", "run-q", allowed_projects=None
    ) == (False, None)
    await close_db()


# --- BUG-2: db_transaction & LocalResultStore.save_result commit cancellation ---


async def test_bug2_db_transaction_mid_commit_cancellation_finishes_commit_without_rollback(
    tmp_path, monkeypatch
):
    await init_db(str(tmp_path / "db"))
    commit_started = asyncio.Event()
    allow_commit = asyncio.Event()
    rollback_calls = 0

    async with get_db("jobs.db") as db:
        await db.execute("CREATE TABLE t_bug2 (val TEXT)")
        await db.commit()
        real_commit = db.commit
        real_rollback = db.rollback

        async def slow_commit() -> None:
            commit_started.set()
            await allow_commit.wait()
            await real_commit()

        async def tracking_rollback() -> None:
            nonlocal rollback_calls
            rollback_calls += 1
            await real_rollback()

        monkeypatch.setattr(db, "commit", slow_commit)
        monkeypatch.setattr(db, "rollback", tracking_rollback)

        async def writer() -> None:
            async with db_transaction(db, immediate=True):
                await db.execute("INSERT INTO t_bug2 VALUES ('durable')")

        task = asyncio.create_task(writer())
        await asyncio.wait_for(commit_started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        allow_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert rollback_calls == 0
        assert not db.in_transaction
        rows = await (await db.execute("SELECT val FROM t_bug2")).fetchall()
        assert [row[0] for row in rows] == ["durable"]
    await close_db()


async def test_bug2_save_result_cancellation_during_commit_preserves_artifact(
    tmp_path, monkeypatch
):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-commit-cancel")

    store = LocalResultStore(str(tmp_path / "results"), lookup)
    commit_started = asyncio.Event()
    allow_commit = asyncio.Event()

    async with get_db("results_meta.db") as db:
        real_commit = db.commit

        async def slow_commit() -> None:
            commit_started.set()
            await allow_commit.wait()
            await real_commit()

        monkeypatch.setattr(db, "commit", slow_commit)

    task = asyncio.create_task(
        store.save_result("job-commit", {"ok": True}, run_id="run-commit-cancel")
    )
    await asyncio.wait_for(commit_started.wait(), timeout=2)
    task.cancel()
    await asyncio.sleep(0)
    allow_commit.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Metadata committed AND results.json must still be intact!
    payload = await store.get_result("job-commit", run_id="run-commit-cancel")
    assert payload.data == {"ok": True}
    await close_db()


# --- BUG-3: queue_run cleans up superseded queued_run_snapshots ---


async def test_bug3_queue_run_deletes_superseded_queued_run_snapshots(tmp_path):
    await init_db(str(tmp_path / "db"))
    store = SQLiteJobStore()
    cfg = _sample_yaml("supersede")
    await store.save_job(
        Job(
            job_id="job-sup",
            project="acme",
            name="supersede",
            status=JobStatus.queued,
            config_yaml=cfg,
            current_run_id="run-1",
            updated_at=NOW,
        )
    )
    replaced = await store.queue_run(
        "job-sup",
        expected_status=JobStatus.queued.value,
        expected_run_id="run-1",
        new_run_id="run-2",
        new_trigger="scheduled",
        queued_at=NOW + timedelta(minutes=1),
        expected_config_yaml=cfg,
    )
    assert replaced is True
    async with get_db("jobs.db", readonly=True) as db:
        rows = await (
            await db.execute(
                "SELECT run_id FROM queued_run_snapshots WHERE job_id = 'job-sup'"
            )
        ).fetchall()
    assert [row[0] for row in rows] == ["run-2"]
    await close_db()


# --- BUG-4: reconciliation tolerates concurrent FileNotFoundError on rmtree / unlink ---


async def test_bug4_reconciliation_tolerates_concurrent_disappearance_on_remove(
    tmp_path, monkeypatch
):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-race")

    store = LocalResultStore(str(tmp_path / "results"), lookup)
    # 1. Orphan directory disappears right as shutil.rmtree runs.
    orphan = tmp_path / "results" / "acme" / "job-race" / "run-orphan"
    orphan.mkdir(parents=True)
    (orphan / "artifact.bin").write_bytes(b"123")
    _backdate_tree(orphan)

    # 2. Stale temp file disappears right as Path.unlink runs.
    meta = await store.save_result("job-temp", {"ok": True}, run_id="run-temp")
    temp_file = Path(meta.file_path) / f".results.json.999.{'a' * 32}.tmp"
    temp_file.write_bytes(b"tmp")
    _backdate_tree(Path(meta.file_path))

    real_rmtree = shutil.rmtree
    real_unlink = Path.unlink

    def racing_rmtree(path, *args, **kwargs):
        real_rmtree(path, *args, **kwargs)
        raise FileNotFoundError(str(path))

    racing_rmtree.avoids_symlink_attacks = True  # type: ignore[attr-defined]

    def racing_unlink(self, *args, **kwargs):
        if self == temp_file:
            real_unlink(self, *args, **kwargs)
            raise FileNotFoundError(str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", racing_rmtree)
    monkeypatch.setattr(Path, "unlink", racing_unlink)

    report = await store.reconcile_artifacts(grace_seconds=86400, dry_run=False, now=NOW)
    assert report.operation_failures == ()
    assert report.directories_removed == 0
    assert report.files_removed == 0
    await close_db()


# --- BUG-5: retention batch propagates lookup error & advances past leading active rows ---


async def test_bug5_retention_propagates_lookup_error_after_committing_confirmed_deletions(
    tmp_path,
):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-err")

    async def flaky_active(_project: str, _name: str, run_id: str) -> bool:
        if run_id == "run-2":
            raise RuntimeError("jobs.db unavailable")
        return False

    store = LocalResultStore(str(tmp_path / "results"), lookup, flaky_active)
    for idx, run_id in enumerate(("run-1", "run-2", "run-3")):
        await store.save_result(f"job-{idx}", {"i": idx}, run_id=run_id)
    async with get_db("results_meta.db") as db:
        for idx, run_id in enumerate(("run-1", "run-2", "run-3")):
            created = (NOW - timedelta(days=40 - idx)).isoformat()
            await db.execute(
                "UPDATE results_meta SET created_at = ? WHERE run_id = ?",
                (created, run_id),
            )
        await db.commit()

    with pytest.raises(RuntimeError, match="jobs.db unavailable"):
        await store.delete_expired(30, limit=10)

    # Confirmed-inactive run-1 was committed before propagating the error!
    assert await store.get_result_metadata("job-0", "run-1") is None
    assert await store.get_result_metadata("job-1", "run-2") is not None
    assert await store.get_result_metadata("job-2", "run-3") is not None
    await close_db()


async def test_bug5_retention_advances_past_leading_active_row_at_limit(tmp_path):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-active-front")

    async def active(_project: str, _name: str, run_id: str) -> bool:
        return run_id == "run-active"

    store = LocalResultStore(str(tmp_path / "results"), lookup, active)
    for run_id in ("run-active", "run-old-1", "run-old-2"):
        await store.save_result(f"job-{run_id}", {"r": run_id}, run_id=run_id)
    async with get_db("results_meta.db") as db:
        for age, run_id in ((45, "run-active"), (40, "run-old-1"), (35, "run-old-2")):
            await db.execute(
                "UPDATE results_meta SET created_at = ? WHERE run_id = ?",
                ((NOW - timedelta(days=age)).isoformat(), run_id),
            )
        await db.commit()

    # With limit=1 and the oldest row active, batch must advance and delete run-old-1!
    deleted = await store.delete_expired(30, limit=1)
    assert deleted == 1
    assert await store.get_result_metadata("job-run-active", "run-active") is not None
    assert await store.get_result_metadata("job-run-old-1", "run-old-1") is None
    assert await store.get_result_metadata("job-run-old-2", "run-old-2") is not None
    await close_db()


# --- BUG-6: client_pool and http_delivery cancellation safety & evicted_hostname logging ---


async def test_bug6_client_pool_eviction_cancel_and_evicted_hostname_logging(caplog):
    evicted_close_started = asyncio.Event()
    allow_evicted_close = asyncio.Event()

    first_client = MagicMock(spec=httpx.AsyncClient)

    async def failing_close() -> None:
        evicted_close_started.set()
        await allow_evicted_close.wait()
        raise RuntimeError("evicted close boom")

    first_client.aclose = AsyncMock(side_effect=failing_close)
    second_client = MagicMock(spec=httpx.AsyncClient)
    second_client.aclose = AsyncMock()
    third_client = MagicMock(spec=httpx.AsyncClient)
    third_client.aclose = AsyncMock()

    clients = iter([first_client, second_client, third_client])
    pool = WebhookClientPool(client_factory=lambda: next(clients), max_size=1)

    c1 = await pool.acquire("evicted.example.com")
    await pool.release("evicted.example.com", c1)

    # Cancel acquire while evicted client's aclose() is in flight: leased client must be released.
    acquire_task = asyncio.create_task(pool.acquire("incoming.example.com"))
    await asyncio.wait_for(evicted_close_started.wait(), timeout=2)
    acquire_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acquire_task

    assert pool.entries["incoming.example.com"].in_flight == 0
    allow_evicted_close.set()
    await asyncio.sleep(0.02)

    # Now verify close failure logs evicted_hostname (not incoming logical_hostname).
    second_client.aclose = AsyncMock(side_effect=RuntimeError("boom"))
    with caplog.at_level(logging.ERROR):
        c3 = await pool.acquire("third.example.com")
    await pool.release("third.example.com", c3)
    assert "incoming.example.com" in caplog.text
    assert "third.example.com" not in caplog.text


async def test_bug6_send_webhook_request_completes_cleanup_on_repeated_cancel():
    response_closed = False
    client_released = False
    stream_started = asyncio.Event()
    close_started = asyncio.Event()
    allow_close = asyncio.Event()

    class _FakeResponse:
        is_stream_consumed = False
        status_code = 200
        is_success = True
        headers: dict[str, str] = {}

        async def aiter_raw(self):
            stream_started.set()
            await asyncio.sleep(10)
            yield b""

        async def aclose(self) -> None:
            nonlocal response_closed
            close_started.set()
            await allow_close.wait()
            response_closed = True

    fake_client = MagicMock(spec=httpx.AsyncClient)
    fake_client.send = AsyncMock(return_value=_FakeResponse())

    async def acquire(_host: str) -> httpx.AsyncClient:
        return fake_client

    async def release(_host: str, _client: httpx.AsyncClient) -> None:
        nonlocal client_released
        await asyncio.sleep(0)
        client_released = True

    resolved = MagicMock(
        sni_hostname="hooks.example.com",
        host_header="hooks.example.com",
        connect_url="https://93.184.216.34/cb",
    )
    cfg = WebhookRequestConfig(url="https://hooks.example.com/cb", headers={}, timeout=5.0)
    task = asyncio.create_task(
        send_webhook_request(
            cfg,
            {"delivery_id": "d-1"},
            acquire_client=acquire,
            release_client=release,
            resolve_url=lambda _url: resolved,
            now_fn=lambda: NOW,
        )
    )
    await asyncio.wait_for(stream_started.wait(), timeout=2)
    task.cancel()
    await asyncio.wait_for(close_started.wait(), timeout=2)
    # Second cancellation during response.aclose() must NOT abort cleanup!
    task.cancel()
    await asyncio.sleep(0)
    allow_close.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert response_closed is True
    assert client_released is True


# --- ACC-1: reconciliation scan accounting ---


async def test_acc1_orphan_dir_with_temp_files_not_double_counted(tmp_path):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-orphan-temp")

    store = LocalResultStore(str(tmp_path / "results"), lookup)
    orphan = tmp_path / "results" / "acme" / "job-orphan-temp" / "run-orphan"
    orphan.mkdir(parents=True)
    (orphan / f".results.json.123.{'b' * 32}.tmp").write_bytes(b"stale-tmp")
    _backdate_tree(orphan)

    report = await store.reconcile_artifacts(grace_seconds=86400, dry_run=True, now=NOW)
    assert report.orphan_candidates == 1
    assert report.stale_temporary_candidates == 0
    assert report.recent_candidates_skipped == 0
    await close_db()


async def test_acc1_deadline_mid_page_does_not_double_count_unprocessed_entries(
    tmp_path, monkeypatch
):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-acc1")

    store = LocalResultStore(str(tmp_path / "results"), lookup)
    for run_id in ("run-a", "run-b", "run-c"):
        d = tmp_path / "results" / "acme" / "job-acc1" / run_id
        d.mkdir(parents=True)
        (d / "data.bin").write_bytes(b"x")
        _backdate_tree(d)

    # All 3 entries scan cleanly while clock=0.0, then clock jumps past deadline
    # during reconciliation of the first entry (via active_run_lookup).
    now_mono = [0.0]

    async def slow_first_active(_p: str, _n: str, run_id: str) -> bool:
        if run_id == "run-a":
            now_mono[0] = 5.0
        return False

    store = LocalResultStore(str(tmp_path / "results"), lookup, slow_first_active)
    monkeypatch.setattr(result_store_module.time, "monotonic", lambda: now_mono[0])

    first = await store.reconcile_artifacts(
        grace_seconds=86400,
        dry_run=True,
        metadata_scan_limit=0,
        filesystem_scan_limit=3,
        deadline=1.0,
        now=NOW,
    )
    now_mono[0] = 0.0
    second = await store.reconcile_artifacts(
        grace_seconds=86400,
        dry_run=True,
        metadata_scan_limit=0,
        filesystem_scan_limit=3,
        deadline=10.0,
        now=NOW,
    )
    assert first.filesystem_entries_inspected == 1
    assert second.filesystem_entries_inspected == 2
    assert first.filesystem_entries_inspected + second.filesystem_entries_inspected == 3
    assert first.orphan_candidates + second.orphan_candidates == 3
    await close_db()


# --- ACC-2: key rotation checkpoints WAL ---


async def test_acc2_key_rotation_checkpoints_wal(tmp_path, monkeypatch):
    old_key = base64.urlsafe_b64encode(b"o" * 32).decode("ascii")
    new_key = base64.urlsafe_b64encode(b"n" * 32).decode("ascii")
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_KEYS", json.dumps({"old": old_key}))
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID", "old")
    get_settings.cache_clear()

    db_dir = tmp_path / "db"
    await init_db(str(db_dir))
    await SQLiteJobStore().save_job(
        Job(job_id="rot-job", project="acme", name="rot-job", config_yaml=_sample_yaml("rot-job"))
    )

    monkeypatch.setenv(
        "SCRAPEYARD_ENCRYPTION_KEYS", json.dumps({"old": old_key, "new": new_key})
    )
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID", "new")
    get_settings.cache_clear()

    statements: list[str] = []
    async with get_db("jobs.db") as db:
        await db.set_trace_callback(statements.append)
    await migrate_persisted_secrets()
    assert any("wal_checkpoint(TRUNCATE)" in stmt for stmt in statements)
    await close_db()


# --- ACC-3: persist_attempt_outcome guards side-effects on transitioned ---


async def test_acc3_persist_attempt_outcome_guards_metrics_and_logs_on_cas_loss(
    monkeypatch, caplog
):
    from scrapeyard.webhook import outcome as outcome_module

    last_success_calls: list[str] = []
    retry_inc_calls = 0
    monkeypatch.setattr(outcome_module, "mark_last_success", last_success_calls.append)

    class _CountingLabel:
        def inc(self) -> None:
            nonlocal retry_inc_calls
            retry_inc_calls += 1

    monkeypatch.setattr(outcome_module.RETRIES, "labels", lambda *_a: _CountingLabel())

    outbox = MagicMock()
    outbox.mark_delivered = AsyncMock(return_value=False)
    outbox.mark_failed = AsyncMock(return_value=False)
    outbox.mark_retryable_failure = AsyncMock(return_value=False)

    reserved = MagicMock(
        delivery_id="del-cas",
        job_id="job-1",
        run_id="run-1",
        event="job.complete",
        attempts=1,
        created_at=NOW,
    )
    policy = RetryPolicy(backoff_base=1.0, backoff_max=10.0, max_attempts=5, max_age_seconds=3600)

    with caplog.at_level(logging.INFO):
        await persist_attempt_outcome(
            outbox,
            reserved,
            WebhookDispatchResult(WebhookDispatchStatus.delivered, 1),
            policy=policy,
            now_fn=lambda: NOW,
        )
        await persist_attempt_outcome(
            outbox,
            reserved,
            WebhookDispatchResult(
                WebhookDispatchStatus.permanent_failed,
                1,
                "HTTP 400",
                WebhookDispatchReason.permanent_http_response,
            ),
            policy=policy,
            now_fn=lambda: NOW,
        )
        await persist_attempt_outcome(
            outbox,
            reserved,
            WebhookDispatchResult(
                WebhookDispatchStatus.retryable_failed,
                1,
                "HTTP 503",
                WebhookDispatchReason.retryable_http_response,
            ),
            policy=policy,
            now_fn=lambda: NOW,
        )

    assert last_success_calls == []
    assert retry_inc_calls == 0
    assert "Webhook permanent failure/dead-letter" not in caplog.text
    assert "Webhook retry scheduled" not in caplog.text


# --- PERF-1: next_pending_wakeup excludes in-flight IDs ---


async def test_perf1_next_pending_wakeup_excludes_inflight_and_avoids_busy_loop(tmp_path):
    await init_db(str(tmp_path / "db"))
    store = SQLiteWebhookOutboxStore()
    now = utc_now()
    await seed_webhook_delivery(
        make_delivery_create("in-flight", next_attempt_at=now - timedelta(seconds=5)),
        now=now - timedelta(seconds=10),
    )
    future_due = now + timedelta(minutes=5)
    await seed_webhook_delivery(
        make_delivery_create("later", next_attempt_at=future_due),
        now=now,
    )

    assert await store.next_pending_wakeup() == (
        now - timedelta(seconds=5),
        now - timedelta(seconds=10),
    )
    assert await store.next_pending_wakeup(exclude_ids={"in-flight"}) == (future_due, now)
    assert await store.next_pending_wakeup(exclude_ids={"in-flight", "later"}) == (None, None)

    # Verify dispatcher waits without 20Hz busy-loop while 1 delivery is in flight.
    in_flight_started = asyncio.Event()
    release_http = asyncio.Event()
    wakeup_calls = 0
    real_wakeup = store.next_pending_wakeup

    async def counting_wakeup(*, exclude_ids=()):
        nonlocal wakeup_calls
        wakeup_calls += 1
        return await real_wakeup(exclude_ids=exclude_ids)

    store.next_pending_wakeup = counting_wakeup  # type: ignore[method-assign]

    async def slow_send(_cfg, _payload):
        in_flight_started.set()
        await release_http.wait()
        return WebhookDispatchResult(WebhookDispatchStatus.delivered, 1)

    dispatcher = HttpWebhookDispatcher(
        outbox_store=store, dispatch_concurrency=1, dispatch_batch_size=2
    )
    dispatcher.send_once = slow_send  # type: ignore[method-assign]
    await dispatcher.startup()
    await asyncio.wait_for(in_flight_started.wait(), timeout=2)
    await asyncio.sleep(0.25)
    calls_during_inflight = wakeup_calls
    release_http.set()
    await dispatcher.shutdown(timeout=2)

    assert calls_during_inflight <= 3
    await close_db()


# --- PERF-5, PERF-6, PERF-9, PERF-10 & API fast-path helpers ---


async def test_api_fast_path_helpers_and_large_config_offload(tmp_path, monkeypatch):
    await init_db(str(tmp_path / "db"))
    job_store = SQLiteJobStore()
    large_yaml = _sample_yaml("big-job", pad_bytes=20 * 1024)
    large_hash = hashlib.sha256(large_yaml.encode("utf-8")).hexdigest()
    await job_store.save_job(
        Job(
            job_id="job-big",
            project="acme",
            name="big-job",
            status=JobStatus.queued,
            config_yaml=large_yaml,
            current_run_id="run-big-1",
            updated_at=NOW,
        )
    )
    await job_store.save_job(
        Job(
            job_id="job-done",
            project="acme",
            name="done-job",
            status=JobStatus.complete,
            config_yaml=_sample_yaml("done-job"),
            current_run_id="run-done",
            updated_at=NOW,
        )
    )

    # list_active_run_identities only includes queued/running with non-null current_run_id.
    assert await job_store.list_active_run_identities() == {("acme", "big-job", "run-big-1")}

    # get_job_with_stats_for_project: unauthorized project raises KeyError without decrypting.
    reveal_calls = 0
    real_reveal = job_rows_module.reveal_text

    def counting_reveal(val: str, *, purpose: str) -> str:
        nonlocal reveal_calls
        reveal_calls += 1
        return real_reveal(val, purpose=purpose)

    monkeypatch.setattr(job_rows_module, "reveal_text", counting_reveal)

    with pytest.raises(KeyError):
        await job_store.get_job_with_stats_for_project(
            "job-big", allowed_projects=frozenset({"other"})
        )
    assert reveal_calls == 0

    # First read of job-big must decrypt (offloaded to thread since >= 16 KiB)
    # to authenticate ciphertext before populating the per-store verified cache.
    thread_ids: list[int] = []
    main_tid = threading.get_ident()

    def tracking_reveal(val: str, *, purpose: str) -> str:
        nonlocal reveal_calls
        reveal_calls += 1
        thread_ids.append(threading.get_ident())
        return real_reveal(val, purpose=purpose)

    monkeypatch.setattr(job_rows_module, "reveal_text", tracking_reveal)
    job_first, run_count, last_run_at, runs, cached_first, cfg_hash_first = (
        await job_store.get_job_with_stats_for_project(
            "job-big",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=lambda h: "redacted-yaml" if h == large_hash else None,
        )
    )
    assert reveal_calls == 1
    assert thread_ids and thread_ids[-1] != main_tid
    assert job_first.job_id == "job-big" and job_first.config_yaml == large_yaml
    assert run_count == 0 and last_run_at is None and runs == []
    assert cached_first is None and cfg_hash_first == large_hash

    # Repeat read with matching verified ciphertext + redaction cache hit skips reveal_text.
    job, run_count, last_run_at, runs, cached, cfg_hash = (
        await job_store.get_job_with_stats_for_project(
            "job-big",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=lambda h: "redacted-yaml" if h == large_hash else None,
        )
    )
    assert reveal_calls == 1
    assert job.job_id == "job-big" and job.config_yaml == ""
    assert run_count == 0 and last_run_at is None and runs == []
    assert cached == "redacted-yaml" and cfg_hash == large_hash

    # Redaction cache miss decrypts again (offloaded to thread since >= 16 KiB).
    job2, _, _, _, cached2, cfg_hash2 = await job_store.get_job_with_stats_for_project(
        "job-big",
        allowed_projects=frozenset({"acme"}),
        redacted_cache_lookup=lambda _h: None,
    )
    assert reveal_calls == 2
    assert job2.config_yaml == large_yaml
    assert cached2 is None and cfg_hash2 == large_hash
    assert thread_ids[-1] != main_tid

    # claim_run & get_queued_run_config work with large config offloaded.
    assert await job_store.get_queued_run_config("job-big", "run-big-1") == large_yaml
    assert await job_store.claim_run("run-big-1", "job-big", "adhoc", large_hash, NOW) is True

    # create_idempotent_job decodes existing row outside write lock.
    idem_job = Job(
        job_id="job-idem",
        project="acme",
        name="idem-job",
        status=JobStatus.queued,
        config_yaml=large_yaml,
        current_run_id="run-idem-1",
        created_at=NOW,
        updated_at=NOW,
    )
    first = await job_store.create_idempotent_job(
        idem_job,
        caller_scope="scope",
        key_digest="k1",
        request_hash=large_hash,
        response_mode="async",
        expires_at=NOW + timedelta(hours=1),
    )
    assert first.action is IdempotentJobAction.created
    second = await job_store.create_idempotent_job(
        idem_job.model_copy(update={"job_id": "job-idem-2", "current_run_id": "run-idem-2"}),
        caller_scope="scope",
        key_digest="k1",
        request_hash=large_hash,
        response_mode="async",
        expires_at=NOW + timedelta(hours=1),
    )
    assert second.action is IdempotentJobAction.matched
    assert second.job.config_yaml == large_yaml

    # LocalResultStore.get_result_for_metadata reads directly without querying results_meta.db.
    async def lookup(_jid: str) -> tuple[str, str]:
        return ("acme", "big-job")

    result_store = LocalResultStore(str(tmp_path / "results"), lookup)
    saved = await result_store.save_result("job-big", {"v": 42}, run_id="run-big-1")
    meta = ResultMetadata(
        job_id="job-big",
        project="acme",
        run_id="run-big-1",
        status="complete",
        record_count=1,
        file_path=saved.file_path,
        created_at=NOW,
    )
    async with get_db("results_meta.db") as db:
        await db.execute("DELETE FROM results_meta")
        await db.commit()
    payload = await result_store.get_result_for_metadata(meta)
    assert payload.run_id == "run-big-1" and payload.data == {"v": 42}
    await close_db()


async def test_perf5_reconcile_terminal_webhook_detects_concurrent_config_change(tmp_path):
    await init_db(str(tmp_path / "db"))
    store = SQLiteJobStore()
    cfg = _sample_yaml("term-cas")
    cfg_hash = hashlib.sha256(cfg.encode("utf-8")).hexdigest()
    await store.save_job(
        Job(
            job_id="job-term",
            project="acme",
            name="term-cas",
            status=JobStatus.queued,
            config_yaml=cfg,
            current_run_id="run-term",
            updated_at=NOW,
        )
    )
    assert await store.claim_run("run-term", "job-term", "adhoc", cfg_hash, NOW) is True
    await store.finalize_owned_run(
        "job-term",
        "run-term",
        "complete",
        1,
        0,
        NOW + timedelta(seconds=10),
        NOW - timedelta(seconds=1),
    )
    async with get_db("jobs.db") as db:
        await db.execute(
            "UPDATE job_runs SET webhook_reconciled_at = NULL WHERE run_id = 'run-term'"
        )
        await db.commit()

    candidates = await store.list_terminal_webhook_candidates()
    assert len(candidates) == 1
    outcome = await store.reconcile_terminal_webhook_candidate(candidates[0], None)
    assert outcome.action is TerminalIntentAction.not_required
    await close_db()


async def test_perf6_active_runs_snapshot_used_once_per_batch_and_page(tmp_path):
    await init_db(str(tmp_path / "db"))
    snapshot_calls = 0
    single_calls = 0

    async def lookup(_jid: str) -> tuple[str, str]:
        return ("acme", "job-snap")

    async def single_active(_p: str, _n: str, run_id: str) -> bool:
        nonlocal single_calls
        single_calls += 1
        return run_id == "run-race-active"

    async def snapshot() -> set[tuple[str, str, str]]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return {("acme", "job-snap", "run-keep-active")}

    store = LocalResultStore(
        str(tmp_path / "results"),
        lookup,
        single_active,
        active_runs_snapshot=snapshot,
    )
    for run_id in ("run-keep-active", "run-del-1", "run-del-2"):
        await store.save_result(f"job-{run_id}", {"r": run_id}, run_id=run_id)
    async with get_db("results_meta.db") as db:
        await db.execute(
            "UPDATE results_meta SET created_at = ?",
            ((NOW - timedelta(days=40)).isoformat(),),
        )
        await db.commit()

    assert await store.delete_expired(30, limit=10) == 2
    assert snapshot_calls == 1
    assert single_calls == 0

    # Reconciliation uses snapshot once for initial screening, single_active only for race recheck.
    for run_id in ("run-keep-active", "run-orphan-1", "run-race-active"):
        d = tmp_path / "results" / "acme" / "job-snap" / run_id
        d.mkdir(parents=True, exist_ok=True)
        (d / "f.bin").write_bytes(b"1")
        _backdate_tree(d)

    snapshot_calls = 0
    single_calls = 0
    report = await store.reconcile_artifacts(grace_seconds=86400, dry_run=False, now=NOW)
    assert snapshot_calls == 1
    # Single-run recheck runs only for orphans not skipped by snapshot (run-orphan-1 & run-race-active).
    assert single_calls == 2
    assert report.directories_removed == 1
    assert report.active_run_race_candidates_skipped == 1
    await close_db()


async def test_perf9_keyring_caches_ciphers_and_perf10_error_store_and_save_result(
    tmp_path, monkeypatch
):
    keyring = EncryptionKeyring.from_settings(required=True)
    assert keyring is not None
    # Two calls reuse the same cipher cleanly and round-trip.
    token = keyring.protect("hello", purpose="test:1")
    assert keyring.reveal(token, purpose="test:1") == "hello"

    await init_db(str(tmp_path / "db"))
    # PERF-10: save_result skips rewriting previous_payload on JsonFileSizeLimitExceeded.
    async def lookup(_jid: str) -> tuple[str, str]:
        return ("acme", "job-p10")

    result_store = LocalResultStore(str(tmp_path / "results"), lookup)
    await result_store.save_result("job-p10", {"small": 1}, run_id="run-1")
    write_bytes_calls = 0
    real_write_bytes = result_store_module.write_bytes_file

    def counting_write_bytes(path, payload):
        nonlocal write_bytes_calls
        write_bytes_calls += 1
        return real_write_bytes(path, payload)

    monkeypatch.setattr(result_store_module, "write_bytes_file", counting_write_bytes)
    with pytest.raises(Exception, match="serialized_result_bytes"):
        await result_store.save_result(
            "job-p10",
            {"big": "x" * 1024},
            run_id="run-1",
            max_serialized_bytes=32,
        )
    assert write_bytes_calls == 0
    assert (await result_store.get_result("job-p10", "run-1")).data == {"small": 1}

    # PERF-10: SQLiteErrorStore skips SELECT 1 when deleted < limit.
    error_store = SQLiteErrorStore()
    await error_store.log_errors(
        [
            ErrorRecord(
                job_id="job-e",
                run_id="run-e",
                project="acme",
                target_url="https://example.com",
                attempt=1,
                timestamp=NOW,
                error_type=ErrorType.http_error,
                http_status=503,
                fetcher_used="basic",
                action_taken=ActionTaken.retry,
            )
            for _ in range(2)
        ]
    )
    statements: list[str] = []
    async with get_db("errors.db") as db:
        await db.set_trace_callback(statements.append)
    deleted, remaining = await error_store.delete_errors_for_job_batch("job-e", limit=5)
    assert (deleted, remaining) == (2, False)
    assert any("BEGIN IMMEDIATE" in stmt for stmt in statements)
    assert not any(stmt.startswith("SELECT 1 FROM errors") for stmt in statements)
    await close_db()


async def test_perf7_outbox_summarize_and_single_update_scrub(tmp_path):
    await init_db(str(tmp_path / "db"))
    store = SQLiteWebhookOutboxStore()
    await seed_webhook_delivery(make_delivery_create("d-del"), now=NOW)
    await seed_webhook_delivery(make_delivery_create("d-fail"), now=NOW)
    await seed_webhook_delivery(make_delivery_create("d-pend"), now=NOW - timedelta(seconds=15))

    await store.mark_delivered("d-del", delivered_at=NOW)
    await store.mark_failed(
        "d-fail",
        failed_at=NOW,
        reason=WebhookFailureReason.permanent_http_response,
        last_error="HTTP 400",
    )
    failed = await fetch_webhook_delivery("d-fail")
    assert failed is not None
    assert failed.status is WebhookDeliveryStatus.failed
    assert failed.delivered_at is None

    summary = await store.summarize(now=NOW)
    assert summary.pending == 1
    assert summary.delivered == 1
    assert summary.failed == 1
    assert summary.oldest_pending_age_seconds == 15.0

    updates: list[str] = []
    async with get_db("jobs.db") as db:
        await db.set_trace_callback(
            lambda sql: updates.append(sql) if sql.lstrip().startswith("UPDATE webhook_deliveries") else None
        )
    scrubbed = await store.scrub_terminal_deliveries(
        delivered_before=NOW + timedelta(seconds=1),
        failed_before=NOW + timedelta(seconds=1),
        scrubbed_at=NOW + timedelta(seconds=2),
        limit=10,
    )
    assert scrubbed.delivered_scrubbed == 1
    assert scrubbed.failed_scrubbed == 1
    assert len(updates) == 1
    await close_db()


def test_dead_code_removals():
    assert not hasattr(LocalResultStore, "_checked_result_dirs")
    assert not hasattr(HttpWebhookDispatcher, "_drain_response")
    assert not hasattr(HttpWebhookDispatcher, "dispatch_concurrency")
    assert "QueuedWebhookDelivery" not in dispatcher_module.__all__
    assert "WebhookClientPool" not in dispatcher_module.__all__
    assert not hasattr(storage_pkg, "SaveResultMeta")
    assert hasattr(job_store_module.SQLiteJobStore, "list_active_run_identities")


# --- Adversarial Fix B1: verified per-store ciphertext cache & integrity checks ---


async def test_b1_verified_job_config_cache_enforces_integrity_keys_and_lru_bounds(
    tmp_path,
    monkeypatch,
):
    await init_db(str(tmp_path / "db"))
    store = SQLiteJobStore()
    other_store = SQLiteJobStore()
    shared_yaml = _sample_yaml("shared-cfg")
    shared_hash = hashlib.sha256(shared_yaml.encode("utf-8")).hexdigest()
    alt_yaml = _sample_yaml("alt-cfg")
    alt_hash = hashlib.sha256(alt_yaml.encode("utf-8")).hexdigest()

    for job_id, name, cfg in (
        ("j1", "j1", shared_yaml),
        ("j2", "j2", shared_yaml),
        ("j-mismatch", "j-mismatch", alt_yaml),
    ):
        await store.save_job(
            Job(job_id=job_id, project="acme", name=name, config_yaml=cfg, updated_at=NOW)
        )

    # Warm j1 on store.
    redacted_cache = {shared_hash: "redacted-shared"}
    job1, _, _, _, cached1, hash1 = await store.get_job_with_stats_for_project(
        "j1",
        allowed_projects=frozenset({"acme"}),
        redacted_cache_lookup=redacted_cache.get,
    )
    assert job1.config_yaml == shared_yaml
    assert cached1 is None and hash1 == shared_hash

    # Repeat read on the same store hits verified_cache without calling reveal_text.
    reveal_calls = 0
    real_reveal = job_rows_module.reveal_text

    def counting_reveal(value: str, *, purpose: str) -> str:
        nonlocal reveal_calls
        reveal_calls += 1
        return real_reveal(value, purpose=purpose)

    monkeypatch.setattr(job_rows_module, "reveal_text", counting_reveal)
    job1_repeat, _, _, _, cached1_repeat, hash1_repeat = await store.get_job_with_stats_for_project(
        "j1",
        allowed_projects=frozenset({"acme"}),
        redacted_cache_lookup=redacted_cache.get,
    )
    assert reveal_calls == 0
    assert job1_repeat.config_yaml == ""
    assert cached1_repeat == "redacted-shared" and hash1_repeat == shared_hash

    # A separate store instance does not share verified cache state.
    _, _, _, _, other_cached, _ = await other_store.get_job_with_stats_for_project(
        "j1",
        allowed_projects=frozenset({"acme"}),
        redacted_cache_lookup=redacted_cache.get,
    )
    assert other_cached is None
    assert reveal_calls == 1

    # Tampering j2's ciphertext (even keeping j2.config_hash == j1.config_hash) fails closed.
    async with get_db("jobs.db") as db:
        await db.execute(
            "UPDATE jobs SET config_yaml = 'syenc:v1:test-v1:AAAA' WHERE job_id = 'j2'"
        )
        await db.commit()
    with pytest.raises(SecretDecryptionError):
        await store.get_job_with_stats_for_project(
            "j2",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=redacted_cache.get,
        )

    # Mismatched DB config_hash cannot bypass decrypt or spoof returned verified_hash.
    async with get_db("jobs.db") as db:
        await db.execute(
            "UPDATE jobs SET config_hash = ? WHERE job_id = 'j-mismatch'",
            (shared_hash,),
        )
        await db.commit()
    mismatch_job, _, _, _, mismatch_cached, mismatch_hash = (
        await store.get_job_with_stats_for_project(
            "j-mismatch",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=redacted_cache.get,
        )
    )
    assert mismatch_cached is None
    assert mismatch_job.config_yaml == alt_yaml
    assert mismatch_hash == alt_hash

    # Tampering j1's ciphertext AFTER warming j1's cache fails closed.
    async with get_db("jobs.db") as db:
        original_j1_ct = (
            await (
                await db.execute("SELECT config_yaml FROM jobs WHERE job_id = 'j1'")
            ).fetchone()
        )[0]
        await db.execute(
            "UPDATE jobs SET config_yaml = 'syenc:v1:test-v1:BBBB' WHERE job_id = 'j1'"
        )
        await db.commit()
    with pytest.raises(SecretDecryptionError):
        await store.get_job_with_stats_for_project(
            "j1",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=redacted_cache.get,
        )

    # Restore j1's valid ciphertext and re-warm cache.
    async with get_db("jobs.db") as db:
        await db.execute(
            "UPDATE jobs SET config_yaml = ? WHERE job_id = 'j1'",
            (original_j1_ct,),
        )
        await db.commit()
    await store.get_job_with_stats_for_project(
        "j1",
        allowed_projects=frozenset({"acme"}),
        redacted_cache_lookup=redacted_cache.get,
    )

    # Retiring j1's key_id from keyring fails closed with SecretDecryptionError.
    rotated_key = base64.urlsafe_b64encode(b"r" * 32).decode("ascii")
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_KEYS", json.dumps({"rotated-v2": rotated_key}))
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID", "rotated-v2")
    get_settings.cache_clear()
    with pytest.raises(SecretDecryptionError, match="unavailable encryption key"):
        await store.get_job_with_stats_for_project(
            "j1",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=redacted_cache.get,
        )

    # Clearing encryption keys after warming cache fails closed with SecretKeyConfigurationError.
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_KEYS", "")
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID", "")
    get_settings.cache_clear()
    with pytest.raises(SecretKeyConfigurationError):
        await store.get_job_with_stats_for_project(
            "j1",
            allowed_projects=frozenset({"acme"}),
            redacted_cache_lookup=redacted_cache.get,
        )

    # Bounded LRU eviction at VERIFIED_JOB_CONFIG_CACHE_ENTRIES (512).
    monkeypatch.setenv(
        "SCRAPEYARD_ENCRYPTION_KEYS",
        '{"test-v1":"MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="}',
    )
    monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID", "test-v1")
    get_settings.cache_clear()
    bounded_cache: OrderedDict[str, tuple[str, str, str | None]] = OrderedDict()
    limit = job_crud_module.VERIFIED_JOB_CONFIG_CACHE_ENTRIES
    for idx in range(limit + 5):
        bounded_cache[f"seed-{idx}"] = ("ct", "pt", "test-v1")
    async with get_db("jobs.db", readonly=True) as db:
        row, runs = await job_crud_module.fetch_job_with_stats_and_runs_for_project(
            db, "j1", allowed_projects=frozenset({"acme"})
        )
    await job_crud_module.build_job_with_stats_for_project(
        row, runs, verified_cache=bounded_cache
    )
    assert len(bounded_cache) == limit
    assert "j1" in bounded_cache
    assert "seed-0" not in bounded_cache
    await close_db()


# --- Adversarial Fix B2: restore_previous on post-replace OSError ---


async def test_b2_save_result_restores_previous_payload_on_post_replace_oserror(
    tmp_path,
    monkeypatch,
):
    await init_db(str(tmp_path / "db"))

    async def lookup(_job_id: str) -> tuple[str, str]:
        return ("acme", "job-b2")

    store = LocalResultStore(str(tmp_path / "results"), lookup)
    await store.save_result("job-b2", {"version": 1}, run_id="run-b2")

    real_fsync = filesystem_module.os.fsync
    fsync_calls = 0

    def fail_dir_fsync_once(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        # Call 1 is the temp file fsync before os.replace; call 2 is the directory
        # fsync AFTER os.replace(tmp, target) has already replaced results.json.
        if fsync_calls == 2:
            raise OSError(errno.EIO, "directory fsync failed")
        real_fsync(fd)

    monkeypatch.setattr(filesystem_module.os, "fsync", fail_dir_fsync_once)
    with pytest.raises(OSError, match="directory fsync failed"):
        await store.save_result("job-b2", {"version": 2}, run_id="run-b2")

    # Even though os.replace wrote version 2, restore_previous must have restored version 1!
    payload = await store.get_result("job-b2", run_id="run-b2")
    assert payload.data == {"version": 1}

    # Pre-replace failures (e.g. TypeError / BudgetExceeded) must still skip unnecessary rewrite.
    write_bytes_calls = 0
    real_write_bytes = result_store_module.write_bytes_file

    def counting_write_bytes(path: str | Path, raw: bytes) -> None:
        nonlocal write_bytes_calls
        write_bytes_calls += 1
        real_write_bytes(path, raw)

    monkeypatch.setattr(result_store_module, "write_bytes_file", counting_write_bytes)
    with pytest.raises(TypeError):
        await store.save_result("job-b2", {(1, 2): "bad-key"}, run_id="run-b2")
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="Circular reference"):
        await store.save_result("job-b2", cyclic, run_id="run-b2")
    with pytest.raises(BudgetExceeded) as exc_info:
        await store.save_result(
            "job-b2",
            {"oversized": "x" * 1024},
            run_id="run-b2",
            max_serialized_bytes=16,
        )
    assert exc_info.value.limit_name is BudgetLimitName.serialized_result_bytes
    assert write_bytes_calls == 0
    assert (await store.get_result("job-b2", run_id="run-b2")).data == {"version": 1}
    await close_db()


# --- Adversarial Fix B4: next_pending_wakeup stays under SQLite 999 bind limit ---


async def test_b4_next_pending_wakeup_respects_sqlite_bind_variable_limit(
    tmp_path,
    monkeypatch,
):
    await init_db(str(tmp_path / "db"))
    store = SQLiteWebhookOutboxStore()
    base = NOW

    # Seed 252 pending deliveries ordered by both next_attempt_at and created_at.
    for idx in range(252):
        ts = base + timedelta(seconds=idx)
        await seed_webhook_delivery(
            make_delivery_create(f"d-{idx:03d}", next_attempt_at=ts),
            now=ts,
        )

    observed_param_counts: list[int] = []
    real_get_db = webhook_outbox_module.get_db

    @asynccontextmanager
    async def spy_get_db(name: str, *, readonly: bool = False):
        async with real_get_db(name, readonly=readonly) as db:
            real_execute = db.execute

            async def counting_execute(sql: str, parameters=()):
                observed_param_counts.append(len(tuple(parameters)))
                return await real_execute(sql, parameters)

            db.execute = counting_execute  # type: ignore[method-assign]
            try:
                yield db
            finally:
                db.execute = real_execute  # type: ignore[method-assign]

    monkeypatch.setattr(webhook_outbox_module, "get_db", spy_get_db)

    # 250 excluded IDs -> single SQL query with 2 * 250 == 500 bound parameters.
    exclude_250 = [f"d-{idx:03d}" for idx in range(250)]
    observed_param_counts.clear()
    due_250, created_250 = await store.next_pending_wakeup(exclude_ids=exclude_250)
    assert due_250 == base + timedelta(seconds=250)
    assert created_250 == base + timedelta(seconds=250)
    assert max(observed_param_counts) == 500

    # 251 excluded IDs -> fallback LIMIT path (never binds 2 * 251 == 502).
    exclude_251 = [f"d-{idx:03d}" for idx in range(251)]
    observed_param_counts.clear()
    due_251, created_251 = await store.next_pending_wakeup(exclude_ids=exclude_251)
    assert due_251 == base + timedelta(seconds=251)
    assert created_251 == base + timedelta(seconds=251)
    assert max(observed_param_counts) <= 500
    assert observed_param_counts == [1, 1]

    # 500 excluded IDs (previously bound 1000 > SQLite's 999 limit!) -> fallback path with 1 param.
    exclude_500 = exclude_251 + [f"synthetic-{idx:03d}" for idx in range(249)]
    assert len(exclude_500) == 500
    observed_param_counts.clear()
    due_500, created_500 = await store.next_pending_wakeup(exclude_ids=exclude_500)
    assert due_500 == base + timedelta(seconds=251)
    assert created_500 == base + timedelta(seconds=251)
    assert max(observed_param_counts) <= 500
    assert observed_param_counts == [1, 1]
    await close_db()
