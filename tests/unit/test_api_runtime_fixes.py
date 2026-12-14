"""Regression tests for API, middleware, runtime, and main fixes."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import signal
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient
from starlette.requests import ClientDisconnect

import scrapeyard.api.middleware as middleware_module
import scrapeyard.api.serializers as serializers_module
import scrapeyard.main as main_module
import scrapeyard.runtime.instance_guard as instance_guard_module
import scrapeyard.storage.database as database_module
import scrapeyard.storage.job_rows as job_rows_module
import scrapeyard.storage.job_store as job_store_module
from scrapeyard.api.auth import (
    AuthenticatedCaller,
    parse_api_credentials,
)
from scrapeyard.api.dependencies import (
    get_domain_guard,
    get_job_store,
    get_result_store,
    get_scheduler,
    get_webhook_dispatcher,
    get_worker_pool,
    reset_cached_dependencies,
)
from scrapeyard.api.middleware import (
    APIKeyAuthMiddleware,
    APIVersionHeaderMiddleware,
    RateLimitMiddleware,
    RequestSizeLimitMiddleware,
)
from scrapeyard.api.result_responses import ResultResponseSizeExceeded
from scrapeyard.api.routes import router
from scrapeyard.api.scrape_submission import (
    IdempotencyContext,
    submit_scrape_job,
    wait_for_persisted_job,
)
from scrapeyard.common.settings import get_settings
from scrapeyard.config.schema import ExecutionMode, FailStrategy, FetcherType
from scrapeyard.engine.domain_guard import LocalDomainGuard
from scrapeyard.models.job import Job, JobMetadata, JobStatus
from scrapeyard.runtime.background import BackgroundLoopMonitor
from scrapeyard.runtime.egress import attest_connected_ip_policy
from scrapeyard.runtime.health import HealthCache, ProbeResult, probe_disk, probe_redis
from scrapeyard.runtime.instance_guard import (
    SingleInstanceLock,
    instance_identity,
    instance_lock_path,
)
from scrapeyard.runtime.metrics import API_REQUESTS, METRICS_REFRESH_FAILURES
from scrapeyard.runtime.stop_signal import StopSignalHook
from scrapeyard.storage.database import close_db, get_db, init_db
from scrapeyard.storage.job_store import SQLiteJobStore
from scrapeyard.storage.result_store import LocalResultStore
from scrapeyard.storage.secret_envelope import SecretKeyConfigurationError
from scrapeyard.storage.types import IdempotentJobAction, IdempotentJobOutcome, ResultMetadata
from scrapeyard.storage.webhook_outbox import WebhookOutboxSummary

_SCRAPE_YAML = """\
project: {project}
name: {name}
execution:
  mode: async
target:
  url: https://example.com
  fetcher: basic
  selectors:
    title: h1
"""


def _credentials():
    return parse_api_credentials(
        json.dumps(
            {
                "alpha-submitter": {
                    "identity": "alpha-svc",
                    "secret": "alpha-submit-secret-00000",
                    "scopes": ["submit"],
                    "projects": ["alpha"],
                },
                "alpha-reader": {
                    "identity": "alpha-read-svc",
                    "secret": "alpha-read-secret-0000000",
                    "scopes": ["read"],
                    "projects": ["alpha"],
                },
                "alpha-deleter": {
                    "identity": "alpha-del-svc",
                    "secret": "alpha-delete-secret-00000",
                    "scopes": ["delete"],
                    "projects": ["alpha"],
                },
                "rot-old": {
                    "identity": "eyebox",
                    "secret": "eyebox-old-secret-0000000",
                    "scopes": ["submit", "read"],
                    "projects": ["alpha"],
                },
                "rot-new": {
                    "identity": "eyebox",
                    "secret": "eyebox-new-secret-0000000",
                    "scopes": ["submit", "read"],
                    "projects": ["alpha"],
                },
            }
        )
    )


def _build_auth_app(
    *,
    job_store=None,
    result_store=None,
    worker_pool=None,
    scheduler=None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(HTTPException, main_module.http_exception_handler)
    app.add_exception_handler(
        RequestValidationError,
        main_module.request_validation_exception_handler,
    )
    app.add_exception_handler(
        ResultResponseSizeExceeded,
        main_module.result_response_size_exceeded_handler,
    )
    app.add_exception_handler(
        SecretKeyConfigurationError,
        main_module.app.exception_handlers[SecretKeyConfigurationError],
    )
    app.add_exception_handler(
        Exception,
        main_module.unhandled_exception_handler,
    )
    app.add_middleware(APIKeyAuthMiddleware, credentials=_credentials())
    if job_store is not None:
        app.dependency_overrides[get_job_store] = lambda: job_store
    if result_store is not None:
        app.dependency_overrides[get_result_store] = lambda: result_store
    if worker_pool is not None:
        app.dependency_overrides[get_worker_pool] = lambda: worker_pool
    if scheduler is not None:
        app.dependency_overrides[get_scheduler] = lambda: scheduler
    return app


def _sync_config(name: str = "sync-test"):
    target = MagicMock(fetcher=FetcherType.basic, pagination=None)
    execution = MagicMock(mode=ExecutionMode.sync, priority=MagicMock(value="normal"))
    execution.fail_strategy = FailStrategy.partial
    config = MagicMock(
        project="alpha",
        execution=execution,
        resolved_targets=MagicMock(return_value=[target]),
    )
    config.name = name
    return config


# --- BUG-1: cancel_job pre-lookup scope enforcement ---


@pytest.mark.asyncio
async def test_cancel_job_without_run_id_closes_existence_oracle_for_submit_only_caller(
    tmp_path,
) -> None:
    await init_db(str(tmp_path / "db"))
    try:
        store = SQLiteJobStore()
        await store.save_job(
            Job(
                job_id="alpha-live",
                project="alpha",
                name="alpha-live",
                config_yaml=_SCRAPE_YAML.format(project="alpha", name="alpha-live"),
                status=JobStatus.queued,
                current_run_id="run-alpha",
                current_trigger="adhoc",
            )
        )
        await store.save_job(
            Job(
                job_id="beta-live",
                project="beta",
                name="beta-live",
                config_yaml=_SCRAPE_YAML.format(project="beta", name="beta-live"),
                status=JobStatus.queued,
                current_run_id="run-beta",
                current_trigger="adhoc",
            )
        )
        worker_pool = SimpleNamespace(
            cancel_run=AsyncMock(
                return_value=SimpleNamespace(outcome=SimpleNamespace(value="cancelled"))
            )
        )
        scheduler = SimpleNamespace(remove_job=MagicMock())
        app = _build_auth_app(job_store=store, worker_pool=worker_pool, scheduler=scheduler)
        headers = {"X-API-Key": "alpha-submit-secret-00000"}

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            own = await client.post("/jobs/alpha-live/cancel", headers=headers)
            other = await client.post("/jobs/beta-live/cancel", headers=headers)
            missing = await client.post("/jobs/no-such-job/cancel", headers=headers)
            exact_own = await client.post(
                "/jobs/alpha-live/cancel?run_id=run-alpha",
                headers=headers,
            )

        assert own.status_code == other.status_code == missing.status_code == 403
        assert own.json() == other.json() == missing.json()
        assert "'delete'" in own.json()["error"]
        assert exact_own.status_code == 204
    finally:
        await close_db()


# --- BUG-2 + PERF-2: get_job fast path, no unauthorized decrypt, redaction cache ---


@pytest.mark.asyncio
async def test_get_job_skips_decryption_for_unauthorized_project_and_on_redaction_cache_hit(
    tmp_path,
    monkeypatch,
) -> None:
    await init_db(str(tmp_path / "db"))
    monkeypatch.setattr(serializers_module, "_redacted_configs", OrderedDict())
    try:
        store = SQLiteJobStore()
        for job_id, project in (("alpha-j", "alpha"), ("beta-j", "beta")):
            await store.save_job(
                Job(
                    job_id=job_id,
                    project=project,
                    name=job_id,
                    config_yaml=(
                        f"project: {project}\nname: {job_id}\n"
                        "webhook:\n  url: https://example.com/hook\n"
                        "  headers:\n    Authorization: Bearer super-secret\n"
                    ),
                    status=JobStatus.queued,
                )
            )

        decrypt_calls = 0
        real_reveal = job_rows_module.reveal_text

        def counting_reveal(value: str, *, purpose: str) -> str:
            nonlocal decrypt_calls
            decrypt_calls += 1
            return real_reveal(value, purpose=purpose)

        redact_calls = 0
        real_redact = serializers_module.redact_sensitive_config_text

        def counting_redact(text: str) -> str:
            nonlocal redact_calls
            redact_calls += 1
            return real_redact(text)

        monkeypatch.setattr(job_rows_module, "reveal_text", counting_reveal)
        monkeypatch.setattr(serializers_module, "redact_sensitive_config_text", counting_redact)

        scheduler = SimpleNamespace(get_next_run_time=MagicMock(return_value=None))
        app = _build_auth_app(job_store=store, scheduler=scheduler)
        headers = {"X-API-Key": "alpha-read-secret-0000000"}

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            denied = await client.get("/jobs/beta-j", headers=headers)
            assert denied.status_code == 404
            assert decrypt_calls == 0
            assert redact_calls == 0

            first = await client.get("/jobs/alpha-j", headers=headers)
            assert first.status_code == 200
            assert "super-secret" not in first.text
            assert decrypt_calls == 1
            assert redact_calls == 1

            second = await client.get("/jobs/alpha-j", headers=headers)
            assert second.status_code == 200
            assert second.json() == first.json()
            assert decrypt_calls == 1
            assert redact_calls == 1
    finally:
        await close_db()


@pytest.mark.asyncio
async def test_get_job_fallback_checks_project_before_get_job_with_stats() -> None:
    fake_store = SimpleNamespace(
        get_job_project=AsyncMock(return_value="beta"),
        get_job_with_stats=AsyncMock(side_effect=AssertionError("must not decrypt unauthorized")),
        get_job_runs=AsyncMock(return_value=[]),
    )
    scheduler = SimpleNamespace(get_next_run_time=MagicMock(return_value=None))
    app = _build_auth_app(job_store=fake_store, scheduler=scheduler)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/jobs/beta-only",
            headers={"X-API-Key": "alpha-read-secret-0000000"},
        )

    assert response.status_code == 404
    fake_store.get_job_project.assert_awaited_once_with("beta-only")
    fake_store.get_job_with_stats.assert_not_awaited()


# --- PERF-3: get_exact_run single readonly DB borrow ---


@pytest.mark.asyncio
async def test_get_exact_run_uses_single_readonly_db_borrow_and_exact_404_messages(
    tmp_path,
    monkeypatch,
) -> None:
    await init_db(str(tmp_path / "db"))
    try:
        store = SQLiteJobStore()
        await store.save_job(
            Job(
                job_id="alpha-run-job",
                project="alpha",
                name="alpha-run-job",
                config_yaml=_SCRAPE_YAML.format(project="alpha", name="alpha-run-job"),
                status=JobStatus.queued,
                current_run_id="run-1",
                current_trigger="adhoc",
            )
        )
        await store.save_job(
            Job(
                job_id="beta-run-job",
                project="beta",
                name="beta-run-job",
                config_yaml=_SCRAPE_YAML.format(project="beta", name="beta-run-job"),
                status=JobStatus.queued,
                current_run_id="run-beta",
                current_trigger="adhoc",
            )
        )

        borrows = 0
        real_get_db = database_module.get_db

        def counting_get_db(name: str, *, readonly: bool = False):
            nonlocal borrows
            borrows += 1
            return real_get_db(name, readonly=readonly)

        monkeypatch.setattr(job_store_module, "get_db", counting_get_db)

        app = _build_auth_app(job_store=store)
        headers = {"X-API-Key": "alpha-read-secret-0000000"}
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            borrows = 0
            ok = await client.get("/jobs/alpha-run-job/runs/run-1", headers=headers)
            assert ok.status_code == 200
            assert borrows == 1

            borrows = 0
            missing_run = await client.get("/jobs/alpha-run-job/runs/no-run", headers=headers)
            assert missing_run.status_code == 404
            assert missing_run.json()["error"] == "Exact run identity is unavailable"
            assert borrows == 1

            borrows = 0
            other_project = await client.get("/jobs/beta-run-job/runs/run-beta", headers=headers)
            assert other_project.status_code == 404
            assert other_project.json()["error"] == "Job 'beta-run-job' not found"
            assert borrows == 1

            borrows = 0
            missing_job = await client.get("/jobs/missing-job/runs/run-1", headers=headers)
            assert missing_job.status_code == 404
            assert missing_job.json()["error"] == "Job 'missing-job' not found"
            assert borrows == 1
    finally:
        await close_db()


# --- ACC-1 + ACC-2: get_results validation & ResultResponseSizeExceeded ---


@pytest.mark.asyncio
async def test_get_results_rejects_empty_and_oversized_run_id() -> None:
    app = _build_auth_app(
        job_store=SimpleNamespace(get_job_metadata=AsyncMock(side_effect=KeyError("missing"))),
        result_store=SimpleNamespace(get_result_metadata=AsyncMock(return_value=None)),
    )
    headers = {"X-API-Key": "alpha-read-secret-0000000"}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        empty = await client.get("/results/job-1?run_id=", headers=headers)
        oversized = await client.get(f"/results/job-1?run_id={'a' * 257}", headers=headers)

    assert empty.status_code == 422
    assert empty.json()["code"] == "validation_error"
    assert oversized.status_code == 422
    assert oversized.json()["code"] == "validation_error"


@pytest.mark.asyncio
async def test_result_response_size_exceeded_returns_500_json_envelope(monkeypatch) -> None:
    fake_job = JobMetadata(
        job_id="big-job",
        project="alpha",
        name="big-job",
        status=JobStatus.complete,
        current_run_id="run-big",
    )
    fake_payload = SimpleNamespace(
        run_id="run-big",
        status="complete",
        data={"payload": "x" * 2048},
    )
    fake_job_store = SimpleNamespace(get_job_metadata=AsyncMock(return_value=fake_job))
    fake_result_store = SimpleNamespace(get_result=AsyncMock(return_value=fake_payload))
    monkeypatch.setattr(
        "scrapeyard.api.routes.get_settings",
        lambda: SimpleNamespace(run_max_serialized_result_bytes=16),
    )

    app = _build_auth_app(job_store=fake_job_store, result_store=fake_result_store)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/results/big-job",
            headers={"X-API-Key": "alpha-read-secret-0000000"},
        )

    assert response.status_code == 500
    assert response.json() == {
        "error": "Result response exceeds the configured response size ceiling",
        "code": "internal_server_error",
        "status_code": 500,
        "details": [],
    }


# --- PERF-6: single to_thread hop + single SHA-256 in _read_valid_yaml_config ---


@pytest.mark.asyncio
async def test_scrape_config_parsing_uses_single_thread_hop_and_reuses_config_hash(
    monkeypatch,
) -> None:
    body = _SCRAPE_YAML.format(project="alpha", name="single-hop")
    expected_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    recorded_hashes: list[str] = []

    async def create_idempotent_job(job: Job, **kwargs) -> IdempotentJobOutcome:
        recorded_hashes.append(kwargs["request_hash"])
        return IdempotentJobOutcome(
            action=IdempotentJobAction.created,
            job=job,
            run_id=job.current_run_id or "run-1",
            response_mode=kwargs["response_mode"],
        )

    fake_job_store = SimpleNamespace(create_idempotent_job=AsyncMock(side_effect=create_idempotent_job))
    fake_worker_pool = SimpleNamespace(enqueue=AsyncMock(return_value=SimpleNamespace()))

    to_thread_calls = 0
    real_to_thread = asyncio.to_thread

    async def counting_to_thread(func, /, *args, **kwargs):
        nonlocal to_thread_calls
        to_thread_calls += 1
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("scrapeyard.api.routes.asyncio.to_thread", counting_to_thread)

    app = _build_auth_app(job_store=fake_job_store, worker_pool=fake_worker_pool)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/scrape",
            content=body,
            headers={
                "X-API-Key": "alpha-submit-secret-00000",
                "content-type": "application/x-yaml",
                "Idempotency-Key": "single-hop-key",
            },
        )
        denied = await client.post(
            "/scrape",
            content=_SCRAPE_YAML.format(project="beta", name="forbidden"),
            headers={
                "X-API-Key": "alpha-submit-secret-00000",
                "content-type": "application/x-yaml",
            },
        )

    assert response.status_code == 202
    assert to_thread_calls == 2  # 1 for allowed request, 1 for denied request
    assert recorded_hashes == [expected_hash]
    assert denied.status_code == 403
    assert "not authorized for project 'beta'" in denied.json()["error"]


# --- PERF-7: get_results & delete_job short-circuits + get_result_for_metadata ---


@pytest.mark.asyncio
async def test_get_results_short_circuits_unauthorized_live_job_without_querying_result_store() -> None:
    beta_job = JobMetadata(
        job_id="beta-live",
        project="beta",
        name="beta-live",
        status=JobStatus.complete,
        current_run_id="run-beta",
    )
    fake_job_store = SimpleNamespace(get_job_metadata=AsyncMock(return_value=beta_job))
    fake_result_store = SimpleNamespace(
        get_result_metadata=AsyncMock(side_effect=AssertionError("must not query metadata")),
        get_result=AsyncMock(side_effect=AssertionError("must not load result")),
    )
    app = _build_auth_app(job_store=fake_job_store, result_store=fake_result_store)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/results/beta-live",
            headers={"X-API-Key": "alpha-read-secret-0000000"},
        )

    assert response.status_code == 404
    fake_result_store.get_result_metadata.assert_not_awaited()
    fake_result_store.get_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_results_retained_uses_get_result_for_metadata_without_second_query(
    tmp_path,
) -> None:
    await init_db(str(tmp_path / "db"))
    try:
        async def _lookup(_job_id: str) -> tuple[str, str]:
            return "alpha", "retained"

        result_store = LocalResultStore(str(tmp_path / "results"), _lookup)
        await result_store.save_result("retained-1", [{"ok": True}], run_id="run-r1")

        # Spy on get_result vs get_result_for_metadata.
        get_result_calls = 0
        for_meta_calls = 0
        real_get_result = result_store.get_result
        real_for_meta = result_store.get_result_for_metadata

        async def spy_get_result(job_id: str, run_id: str | None = None):
            nonlocal get_result_calls
            get_result_calls += 1
            return await real_get_result(job_id, run_id=run_id)

        async def spy_for_meta(meta: ResultMetadata):
            nonlocal for_meta_calls
            for_meta_calls += 1
            return await real_for_meta(meta)

        result_store.get_result = spy_get_result  # type: ignore[method-assign]
        result_store.get_result_for_metadata = spy_for_meta  # type: ignore[method-assign]

        fake_job_store = SimpleNamespace(
            get_job_metadata=AsyncMock(side_effect=KeyError("retained-1")),
        )
        app = _build_auth_app(job_store=fake_job_store, result_store=result_store)

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.get(
                "/results/retained-1",
                headers={"X-API-Key": "alpha-read-secret-0000000"},
            )

        assert response.status_code == 200
        assert response.json()["run_id"] == "run-r1"
        assert for_meta_calls == 1
        assert get_result_calls == 0
    finally:
        await close_db()


@pytest.mark.asyncio
async def test_delete_job_short_circuits_absent_and_unauthorized_without_write_reservation() -> None:
    beta_job = JobMetadata(
        job_id="beta-j",
        project="beta",
        name="beta-j",
        status=JobStatus.failed,
    )

    async def get_meta(job_id: str) -> JobMetadata:
        if job_id == "beta-j":
            return beta_job
        raise KeyError(job_id)

    fake_job_store = SimpleNamespace(
        get_job_metadata=AsyncMock(side_effect=get_meta),
        reserve_job_deletion=AsyncMock(side_effect=AssertionError("must not acquire write lock")),
    )
    app = _build_auth_app(job_store=fake_job_store)
    headers = {"X-API-Key": "alpha-delete-secret-00000"}

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        absent = await client.delete("/jobs/missing-job", headers=headers)
        unauthorized = await client.delete("/jobs/beta-j", headers=headers)

    assert absent.status_code == 204
    assert unauthorized.status_code == 204
    fake_job_store.reserve_job_deletion.assert_not_awaited()


# --- BUG-8 + PERF-5: scrape_submission metadata read & mid-wait deletion ---


@pytest.mark.asyncio
async def test_wait_for_persisted_job_returns_false_when_job_deleted_mid_wait() -> None:
    job_store = AsyncMock()
    job_store.get_job_metadata.side_effect = KeyError("deleted-job")

    completed = await wait_for_persisted_job(
        "deleted-job",
        job_store=job_store,
        timeout_seconds=5,
        poll_delay_seconds=0.01,
    )

    assert completed is False


@pytest.mark.asyncio
async def test_submit_scrape_job_uses_metadata_and_handles_mid_wait_deletion() -> None:
    job_store = AsyncMock()
    worker_pool = AsyncMock()

    async def create_idempotent(job: Job, **kwargs) -> IdempotentJobOutcome:
        return IdempotentJobOutcome(
            action=IdempotentJobAction.created,
            job=job,
            run_id=job.current_run_id or "run-1",
            response_mode=kwargs["response_mode"],
        )

    class _InstantHandle:
        async def result(self, timeout=None, *, poll_delay=0.5):
            return None

    job_store.create_idempotent_job.side_effect = create_idempotent
    job_store.get_job_metadata.side_effect = KeyError("deleted-mid-wait")
    job_store.get_job.side_effect = AssertionError("must not decrypt full job")
    worker_pool.enqueue.return_value = _InstantHandle()

    submission = await submit_scrape_job(
        config_yaml="project: alpha",
        config=_sync_config(),
        job_store=job_store,
        worker_pool=worker_pool,
        sync_timeout_seconds=5,
        sync_poll_delay_seconds=0.05,
        idempotency=IdempotencyContext(caller_scope="alpha", key_digest="k1"),
        config_hash="precomputed-hash-123",
    )

    assert submission.completed is False
    assert submission.status == JobStatus.cancelled.value
    job_store.get_job.assert_not_awaited()
    assert job_store.create_idempotent_job.await_args.kwargs["request_hash"] == "precomputed-hash-123"


# --- PERF-1 + BUG-4 + ACC-4 + BUG-7 + PERF-8 + DEAD CODE: middleware & auth ---


@pytest.mark.asyncio
async def test_rate_limit_o1_rejection_at_saturation_and_fresh_boot_pruning() -> None:
    async def noop_app(_scope, _receive, _send) -> None:
        return None

    now = [0.0]
    middleware = RateLimitMiddleware(
        noop_app,
        requests=5,
        window_seconds=10.0,
        clock=lambda: now[0],
        max_keys=3,
    )
    assert not hasattr(middleware, "_lock")

    # Fresh boot (t=0.0): populate up to max_keys.
    assert await middleware._record_or_reject("ip:1", 0.0) is None
    assert await middleware._record_or_reject("ip:2", 1.0) is None
    assert await middleware._record_or_reject("ip:3", 2.0) is None

    scan_calls = 0
    real_prune = middleware._prune_expired_keys

    def spy_prune(cutoff: float, current: float, *, force: bool = False) -> float | None:
        nonlocal scan_calls
        if force or current >= middleware._last_prune_at + middleware.window_seconds:
            scan_calls += 1
        return real_prune(cutoff, current, force=force)

    middleware._prune_expired_keys = spy_prune  # type: ignore[method-assign]

    # While saturated and before earliest expiry (10.0), rejections must be O(1) without scanning.
    for index in range(200):
        retry_after = await middleware._record_or_reject(f"ip:flood-{index}", 5.0)
        assert retry_after == pytest.approx(5.0)
    assert scan_calls == 0

    # At earliest expiry (10.0), one prune removes ip:1 and admits ip:new.
    assert await middleware._record_or_reject("ip:new", 10.0) is None
    assert scan_calls == 1
    assert "ip:1" not in middleware._requests_by_key
    assert "ip:new" in middleware._requests_by_key

    # Now saturated again with _last_prune_at=10.0 and earliest_expiry=11.0 (ip:2).
    # Rejections at t=10.5 are O(1); at t=11.0 forced prune runs once (periodic prune is skipped).
    for index in range(50):
        assert await middleware._record_or_reject(f"ip:flood2-{index}", 10.5) == pytest.approx(0.5)
    assert scan_calls == 1
    assert await middleware._record_or_reject("ip:new2", 11.0) is None
    assert scan_calls == 2
    assert "ip:2" not in middleware._requests_by_key
    assert "ip:new2" in middleware._requests_by_key


@pytest.mark.asyncio
async def test_rate_limit_shares_bucket_across_rotated_credentials_with_same_identity() -> None:
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    now = [50.0]
    app.add_middleware(
        RateLimitMiddleware,
        requests=2,
        window_seconds=60.0,
        credentials=_credentials(),
        clock=lambda: now[0],
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        first = await client.get("/ping", headers={"X-API-Key": "eyebox-old-secret-0000000"})
        second = await client.get("/ping", headers={"X-API-Key": "eyebox-new-secret-0000000"})
        third = await client.get("/ping", headers={"X-API-Key": "eyebox-old-secret-0000000"})
        other = await client.get("/ping", headers={"X-API-Key": "alpha-read-secret-0000000"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    assert other.status_code == 200


@pytest.mark.asyncio
async def test_auth_middleware_audits_413_on_streaming_overflow_and_reuses_caller(caplog) -> None:
    seen_callers: list[AuthenticatedCaller] = []
    app = FastAPI()

    @app.post("/upload")
    async def upload(request: Request) -> dict[str, int]:
        seen_callers.append(request.state.caller)
        body = await request.body()
        return {"size": len(body)}

    app.add_middleware(APIKeyAuthMiddleware, credentials=_credentials())
    app.add_middleware(RequestSizeLimitMiddleware, max_bytes=4)
    caplog.set_level(logging.INFO, logger="scrapeyard.api.middleware")

    async def oversized_chunks():
        yield b"123"
        yield b"456"

    headers = {"X-API-Key": "alpha-submit-secret-00000"}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        ok1 = await client.post("/upload", content=b"ok", headers=headers)
        ok2 = await client.post("/upload", content=b"ok", headers=headers)
        too_big = await client.post("/upload", content=oversized_chunks(), headers=headers)

    assert ok1.status_code == ok2.status_code == 200
    assert too_big.status_code == 413
    assert seen_callers[0] is seen_callers[1]
    assert "status_code=413" in caplog.text
    assert "status_code=500" not in caplog.text


@pytest.mark.asyncio
async def test_version_header_skips_non_http_and_dead_symbols_removed() -> None:
    received_send = None

    async def inner(_scope, _receive, send) -> None:
        nonlocal received_send
        received_send = send

    async def outer_send(_message) -> None:
        return None

    async def receive() -> dict[str, str]:
        return {"type": "lifespan.startup"}

    mw = APIVersionHeaderMiddleware(inner)
    await mw({"type": "lifespan"}, receive, outer_send)

    assert received_send is outer_send
    assert not hasattr(middleware_module, "_api_key_is_valid")
    assert "authentication_enabled" not in AuthenticatedCaller.__dataclass_fields__


# --- ACC-5 + Wave 1 wiring: dependencies.py ---


def test_dependencies_wire_domain_guard_max_domains_scheduler_notifier_and_active_snapshot(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SCRAPEYARD_DOMAIN_RATE_LIMIT_MAX_DOMAINS", "321")
    monkeypatch.setenv("SCRAPEYARD_DOMAIN_RATE_LIMIT_SHARED", "false")
    get_settings.cache_clear()
    reset_cached_dependencies()
    try:
        guard = get_domain_guard()
        assert isinstance(guard, LocalDomainGuard)
        assert guard._max_domains == 321

        scheduler = get_scheduler()
        assert scheduler._webhook_notifier is get_webhook_dispatcher()

        result_store = get_result_store()
        assert isinstance(result_store, LocalResultStore)
        assert result_store._active_runs_snapshot is not None
    finally:
        reset_cached_dependencies()
        get_settings.cache_clear()


# --- BUG-3 + PERF-4 + BUG-4 + BUG-5 + ACC-3 + ACC-6: main.py ---


@pytest.mark.asyncio
async def test_refresh_metrics_runs_probes_concurrently_single_flight_and_updates_timestamp_after(
    monkeypatch,
    tmp_path,
) -> None:
    started_disk = 0
    release_disk = threading.Event()
    disk_entered = threading.Event()
    queue_entered = asyncio.Event()
    webhook_entered = asyncio.Event()
    memory_entered = threading.Event()
    probe_finished_at = 0.0

    def slow_disk_usage(_path: str):
        nonlocal started_disk
        started_disk += 1
        disk_entered.set()
        release_disk.wait(timeout=2.0)
        raise RuntimeError("unexpected disk failure")

    async def slow_queue():
        nonlocal probe_finished_at
        queue_entered.set()
        # Only succeeds if webhook_entered runs concurrently with queue_operational_snapshot.
        await asyncio.wait_for(webhook_entered.wait(), timeout=1.0)
        probe_finished_at = max(probe_finished_at, time.monotonic())
        return {"high": (1, 0.5)}

    async def slow_webhook():
        nonlocal probe_finished_at
        webhook_entered.set()
        await asyncio.wait_for(queue_entered.wait(), timeout=1.0)
        probe_finished_at = max(probe_finished_at, time.monotonic())
        return WebhookOutboxSummary(0, 0, 0, None, 0, 0, 0)

    def slow_memory(_limit: int) -> float:
        memory_entered.set()
        assert disk_entered.wait(timeout=1.0)
        return 256.0

    pool = SimpleNamespace(
        active_tasks=0,
        active_browsers=0,
        max_concurrent=2,
        max_browsers=1,
        queue_operational_snapshot=slow_queue,
    )
    outbox = SimpleNamespace(summarize=slow_webhook)
    settings = SimpleNamespace(
        metrics_refresh_interval_seconds=30.0,
        health_probe_timeout_seconds=0.06,
        storage_results_dir=str(tmp_path),
        workers_memory_limit_mb=1024,
    )
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module.shutil, "disk_usage", slow_disk_usage)
    monkeypatch.setattr(main_module, "memory_headroom_mb", slow_memory)
    monkeypatch.setattr(main_module, "get_worker_pool", lambda: pool)
    monkeypatch.setattr(main_module.app.state, "webhook_outbox_store", outbox, raising=False)
    monkeypatch.setattr(
        main_module,
        "_background_probes",
        lambda: {"worker": ProbeResult(True)},
    )
    monkeypatch.setattr(main_module, "_metrics_refreshed_at", float("-inf"))

    try:
        await main_module._refresh_metrics()
        assert queue_entered.is_set()
        assert webhook_entered.is_set()
        assert memory_entered.is_set()
        assert disk_entered.is_set()
        assert main_module._metrics_refreshed_at >= probe_finished_at
        assert started_disk == 1

        # Trigger a second refresh while the first disk probe is still blocked: single-flight reuses it.
        monkeypatch.setattr(main_module, "_metrics_refreshed_at", float("-inf"))
        await main_module._refresh_metrics()
        assert started_disk == 1
    finally:
        release_disk.set()

    # Wait briefly for blocked thread to finish and then verify RuntimeError is caught cleanly.
    await asyncio.sleep(0.02)
    failures_before = (
        METRICS_REFRESH_FAILURES.labels("result_storage")._value.get()
    )
    monkeypatch.setattr(
        main_module.shutil,
        "disk_usage",
        lambda _path: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(main_module, "_metrics_refreshed_at", float("-inf"))
    await main_module._refresh_metrics()
    failures_after = (
        METRICS_REFRESH_FAILURES.labels("result_storage")._value.get()
    )
    assert failures_after == failures_before + 1


@pytest.mark.asyncio
async def test_client_disconnect_returns_499_without_5xx_metrics_or_error_logs(caplog) -> None:
    async def _disconnect_route() -> None:
        raise ClientDisconnect

    def _status_count(status_class: str) -> float:
        return sum(
            sample.value
            for family in API_REQUESTS.collect()
            for sample in family.samples
            if sample.name == "scrapeyard_api_requests_total"
            and sample.labels.get("route") == "/_test/disconnect"
            and sample.labels.get("status_class") == status_class
        )

    existing_routes = list(main_module.app.router.routes)
    caplog.set_level(logging.INFO, logger="scrapeyard.main")
    count_4xx_before = _status_count("4xx")
    count_5xx_before = _status_count("5xx")
    try:
        main_module.app.add_api_route("/_test/disconnect", _disconnect_route)
        async with AsyncClient(
            transport=ASGITransport(app=main_module.app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            response = await client.get("/_test/disconnect")
    finally:
        main_module.app.router.routes[:] = existing_routes

    assert response.status_code == 499
    assert _status_count("4xx") == count_4xx_before + 1
    assert _status_count("5xx") == count_5xx_before
    error_records = [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ]
    assert error_records == []


@pytest.mark.asyncio
async def test_queue_depth_readiness_probe_redacts_redis_credentials() -> None:
    pool = SimpleNamespace(
        queue_depths=AsyncMock(
            side_effect=ConnectionError("cannot reach redis://admin:s3cr3t@redis.internal:6379/0")
        )
    )
    _depths, probe = await main_module._queue_depth_readiness_probe(pool, timeout=1.0)

    assert probe.ok is False
    assert probe.detail is not None
    assert "s3cr3t" not in probe.detail
    assert "admin" not in probe.detail
    assert "redis://redis.internal:6379/0" in probe.detail


# --- BUG-4 + BUG-6 + ACC-3: runtime/health.py ---


@pytest.mark.asyncio
async def test_health_cache_bounds_joining_caller_timeout_and_fresh_boot_init() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_summary():
        started.set()
        await release.wait()
        return [("alpha", JobStatus.complete.value, 1)]

    cache = HealthCache(lambda: SimpleNamespace(summary_by_project=slow_summary), cache_ttl_seconds=60)
    assert cache._projects_cache_refreshed_at == float("-inf")

    caller1 = asyncio.create_task(cache.project_summary(timeout=5.0))
    await started.wait()

    with pytest.raises(TimeoutError):
        await cache.project_summary(timeout=0.02)
    assert not caller1.done()

    # Caller 1's shared refresh must not have been cancelled by caller 2's timeout.
    release.set()
    summary = await asyncio.wait_for(caller1, timeout=1.0)
    assert summary["alpha"]["job_count"] == 1


@pytest.mark.asyncio
async def test_probe_redis_and_probe_disk_sanitize_credentials_and_paths(monkeypatch) -> None:
    pool = SimpleNamespace(
        ping=AsyncMock(
            side_effect=ConnectionError("auth failed on redis://user:topsecret@10.0.0.5:6379/0")
        )
    )
    redis_res = await probe_redis(pool)
    assert redis_res.ok is False
    assert redis_res.detail is not None
    assert "topsecret" not in redis_res.detail
    assert "redis://10.0.0.5:6379/0" in redis_res.detail

    secret_dir = "/var/lib/scrapeyard/private-tenant-dir"
    disk_missing = probe_disk(secret_dir, min_free_mb=10)
    assert disk_missing.ok is False
    assert disk_missing.detail is not None
    assert secret_dir not in disk_missing.detail

    monkeypatch.setattr(
        "scrapeyard.runtime.health.shutil.disk_usage",
        lambda _p: SimpleNamespace(free=1 * 1024 * 1024),
    )
    disk_low = probe_disk(secret_dir, min_free_mb=100)
    assert disk_low.ok is False
    assert disk_low.detail == "only 1MB free (min 100MB)"
    assert secret_dir not in disk_low.detail


# --- ACC-7 + DEAD CODE: runtime/background.py ---


@pytest.mark.asyncio
async def test_background_loop_monitor_treats_zero_timestamp_as_healthy_and_drops_dead_property() -> None:
    now = [-10.0]
    monitor = BackgroundLoopMonitor("cleanup", interval_seconds=1.0, clock=lambda: now[0])
    task = asyncio.create_task(asyncio.Event().wait())
    monitor.bind(task)
    try:
        now[0] = 0.0
        monitor.record_success()
        now[0] = 0.5
        assert monitor.background_ok is True
        assert not hasattr(BackgroundLoopMonitor, "last_success_at")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# --- BUG-9: runtime/instance_guard.py ---


def test_single_instance_lock_closes_fd_on_base_exception_and_uses_cloexec(
    tmp_path,
    monkeypatch,
) -> None:
    db_dir = tmp_path / "db"
    lock = SingleInstanceLock(
        instance_lock_path(str(db_dir)),
        instance_identity(
            db_dir=str(db_dir),
            queue_name="q",
            redis_dsn="redis://127.0.0.1:6379/0",
        ),
    )
    observed_flags: list[int] = []
    closed_fds: list[int] = []
    real_open = os.open
    real_close = os.close

    def spy_open(path, flags, mode=0o777):
        observed_flags.append(flags)
        return real_open(path, flags, mode)

    def spy_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def interrupt_flock(_fd: int, _op: int) -> None:
        raise KeyboardInterrupt("interrupted during flock")

    monkeypatch.setattr(instance_guard_module.os, "open", spy_open)
    monkeypatch.setattr(instance_guard_module.os, "close", spy_close)
    monkeypatch.setattr(instance_guard_module.fcntl, "flock", interrupt_flock)

    with pytest.raises(KeyboardInterrupt):
        lock.acquire()

    assert len(observed_flags) == 1
    assert observed_flags[0] & os.O_CLOEXEC
    assert len(closed_fds) == 1
    assert lock.acquired is False


# --- BUG-10: runtime/stop_signal.py ---


def test_stop_signal_hook_double_install_is_idempotent_without_recursion(request) -> None:
    original = signal.getsignal(signal.SIGUSR1)
    request.addfinalizer(lambda: signal.signal(signal.SIGUSR1, original))
    seen: list[int] = []

    def handler(signum: int, _frame) -> None:
        seen.append(signum)

    signal.signal(signal.SIGUSR1, handler)
    on_stop = MagicMock()
    hook = StopSignalHook(on_stop, signals=(signal.SIGUSR1,))

    assert hook.install() is True
    assert hook.install() is True
    signal.raise_signal(signal.SIGUSR1)

    on_stop.assert_called_once_with()
    assert seen == [signal.SIGUSR1]

    hook.restore()
    assert signal.getsignal(signal.SIGUSR1) is handler


# --- ACC-8: runtime/egress.py ---


@pytest.mark.asyncio
async def test_egress_attestation_accepts_eperm_as_denied_challenge(monkeypatch) -> None:
    from tests.unit.test_egress_policy import _settings, _start_controlled_probe, _stop_servers

    challenge, liveness, challenge_port, liveness_port = await _start_controlled_probe()
    real_open_connection = asyncio.open_connection

    async def open_with_eperm(host, port, *args, **kwargs):
        if port == challenge_port:
            raise OSError(errno.EPERM, "Operation not permitted")
        return await real_open_connection(host, port, *args, **kwargs)

    monkeypatch.setattr(asyncio, "open_connection", open_with_eperm)
    try:
        await attest_connected_ip_policy(_settings(challenge_port, liveness_port))
    finally:
        await _stop_servers(challenge, liveness)


# --- Adversarial Fix B1: GET /jobs/{id} integrity, key removal, and cache poisoning ---


@pytest.mark.asyncio
async def test_b1_get_job_fails_closed_on_tampered_ciphertext_missing_keys_and_hash_mismatch(
    tmp_path,
    monkeypatch,
) -> None:
    await init_db(str(tmp_path / "db"))
    monkeypatch.setattr(serializers_module, "_redacted_configs", OrderedDict())
    try:
        store = SQLiteJobStore()
        shared_cfg = (
            "project: alpha\nname: j1\n"
            "webhook:\n  url: https://example.com/hook\n"
            "  headers:\n    Authorization: Bearer shared-secret\n"
        )
        victim_cfg = (
            "project: alpha\nname: victim\n"
            "webhook:\n  url: https://example.com/victim\n"
            "  headers:\n    Authorization: Bearer victim-secret\n"
        )
        attacker_cfg = (
            "project: alpha\nname: attacker\n"
            "webhook:\n  url: https://example.com/attacker\n"
            "  headers:\n    Authorization: Bearer attacker-secret\n"
        )
        victim_hash = hashlib.sha256(victim_cfg.encode("utf-8")).hexdigest()

        for job_id, name, cfg in (
            ("j1", "j1", shared_cfg),
            ("j2", "j2", shared_cfg),
            ("j-victim", "victim", victim_cfg),
            ("j-mismatch", "attacker", attacker_cfg),
        ):
            await store.save_job(
                Job(
                    job_id=job_id,
                    project="alpha",
                    name=name,
                    config_yaml=cfg,
                    status=JobStatus.queued,
                )
            )

        decrypt_calls = 0
        real_reveal = job_rows_module.reveal_text

        def counting_reveal(value: str, *, purpose: str) -> str:
            nonlocal decrypt_calls
            decrypt_calls += 1
            return real_reveal(value, purpose=purpose)

        redact_calls = 0
        real_redact = serializers_module.redact_sensitive_config_text

        def counting_redact(text: str) -> str:
            nonlocal redact_calls
            redact_calls += 1
            return real_redact(text)

        monkeypatch.setattr(job_rows_module, "reveal_text", counting_reveal)
        monkeypatch.setattr(serializers_module, "redact_sensitive_config_text", counting_redact)

        scheduler = SimpleNamespace(get_next_run_time=MagicMock(return_value=None))
        app = _build_auth_app(job_store=store, scheduler=scheduler)
        headers = {"X-API-Key": "alpha-read-secret-0000000"}

        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            # 1. Repeat GET /jobs/j1 keeps decrypt_calls == 1 and redact_calls == 1.
            r1 = await client.get("/jobs/j1", headers=headers)
            r2 = await client.get("/jobs/j1", headers=headers)
            assert r1.status_code == r2.status_code == 200
            assert r1.json() == r2.json()
            assert "shared-secret" not in r1.text
            assert decrypt_calls == 1
            assert redact_calls == 1

            # 2. Tampering j2's ciphertext (same config_hash as j1) fails closed with 500.
            async with get_db("jobs.db") as db:
                await db.execute(
                    "UPDATE jobs SET config_yaml = 'syenc:v1:test-v1:AAAA' WHERE job_id = 'j2'"
                )
                await db.commit()
            tampered_j2 = await client.get("/jobs/j2", headers=headers)
            assert tampered_j2.status_code == 500

            # 3. Tampering j1's own ciphertext after warming cache fails closed with 500.
            async with get_db("jobs.db") as db:
                await db.execute(
                    "UPDATE jobs SET config_yaml = 'syenc:v1:test-v1:BBBB' WHERE job_id = 'j1'"
                )
                await db.commit()
            tampered_j1 = await client.get("/jobs/j1", headers=headers)
            assert tampered_j1.status_code == 500

            # 4. A row with mismatched DB config_hash cannot poison _redacted_configs.
            async with get_db("jobs.db") as db:
                await db.execute(
                    "UPDATE jobs SET config_hash = ? WHERE job_id = 'j-mismatch'",
                    (victim_hash,),
                )
                await db.commit()
            mismatch_first = await client.get("/jobs/j-mismatch", headers=headers)
            assert mismatch_first.status_code == 200
            assert "https://example.com/attacker" in mismatch_first.json()["config_yaml"]
            assert "https://example.com/victim" not in mismatch_first.json()["config_yaml"]

            victim_read = await client.get("/jobs/j-victim", headers=headers)
            assert victim_read.status_code == 200
            assert "https://example.com/victim" in victim_read.json()["config_yaml"]
            assert "https://example.com/attacker" not in victim_read.json()["config_yaml"]

            mismatch_second = await client.get("/jobs/j-mismatch", headers=headers)
            assert mismatch_second.status_code == 200
            assert "https://example.com/attacker" in mismatch_second.json()["config_yaml"]
            assert "https://example.com/victim" not in mismatch_second.json()["config_yaml"]

            # 5. Clearing encryption keys after warming cache fails closed with 503.
            monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_KEYS", "")
            monkeypatch.setenv("SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID", "")
            get_settings.cache_clear()
            no_keys = await client.get("/jobs/j-victim", headers=headers)
            assert no_keys.status_code == 503
            assert no_keys.json()["error"] == "Service encryption configuration is unavailable"
    finally:
        await close_db()


# --- Adversarial Fix B3: exact O(1) Retry-After under saturation when earliest key renews ---


@pytest.mark.asyncio
async def test_b3_rate_limit_exact_o1_retry_after_when_earliest_key_renews() -> None:
    async def noop_app(_scope, _receive, _send) -> None:
        return None

    now = [0.0]
    middleware = RateLimitMiddleware(
        noop_app,
        requests=5,
        window_seconds=10.0,
        clock=lambda: now[0],
        max_keys=3,
    )
    assert isinstance(middleware._requests_by_key, OrderedDict)
    assert not hasattr(middleware, "_earliest_expiry")

    assert await middleware._record_or_reject("ip:1", 0.0) is None
    assert await middleware._record_or_reject("ip:2", 1.0) is None
    assert await middleware._record_or_reject("ip:3", 2.0) is None

    # Renew ip:1 at t=4.0: ip:1 now expires at 14.0, so ip:2 (expires at 11.0) is earliest!
    assert await middleware._record_or_reject("ip:1", 4.0) is None
    assert list(middleware._requests_by_key) == ["ip:2", "ip:3", "ip:1"]

    prune_calls = 0
    real_prune = middleware._prune_expired_keys

    def spy_prune(cutoff: float, current: float, *, force: bool = False) -> None:
        nonlocal prune_calls
        if force or current >= middleware._last_prune_at + middleware.window_seconds:
            prune_calls += 1
        real_prune(cutoff, current, force=force)

    middleware._prune_expired_keys = spy_prune  # type: ignore[method-assign]

    # At t=5.0, exact Retry-After must be 6.0 (ip:2 expires at 11.0), NOT stale 5.0!
    for index in range(100):
        retry_after = await middleware._record_or_reject(f"ip:flood-{index}", 5.0)
        assert retry_after == pytest.approx(6.0)
    assert prune_calls == 0

    # At t=10.0 (ip:1's old expiry), periodic prune breaks immediately at ip:2; still saturated.
    assert await middleware._record_or_reject("ip:still-blocked", 10.0) == pytest.approx(1.0)
    assert prune_calls == 1
    assert list(middleware._requests_by_key) == ["ip:2", "ip:3", "ip:1"]

    # At t=10.5, rejections are O(1) with exact Retry-After == 0.5 and zero prune scans.
    for index in range(50):
        assert await middleware._record_or_reject(f"ip:flood2-{index}", 10.5) == pytest.approx(0.5)
    assert prune_calls == 1

    # At t=11.0, ip:2 expires and ip:4 is admitted; ip:3 becomes the earliest-expiring key (12.0).
    assert await middleware._record_or_reject("ip:4", 11.0) is None
    assert prune_calls == 2
    assert list(middleware._requests_by_key) == ["ip:3", "ip:1", "ip:4"]
    assert await middleware._record_or_reject("ip:5", 11.2) == pytest.approx(0.8)
    assert prune_calls == 2

    # End-to-end ASGI Retry-After header check after renewal.
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    http_now = [0.0]
    app.add_middleware(
        RateLimitMiddleware,
        requests=5,
        window_seconds=10.0,
        clock=lambda: http_now[0],
        max_keys=2,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        transport.client = ("10.0.0.1", 1111)
        assert (await client.get("/ping")).status_code == 200
        http_now[0] = 2.0
        transport.client = ("10.0.0.2", 1111)
        assert (await client.get("/ping")).status_code == 200
        # Renew 10.0.0.1 at t=4.0 -> earliest expiry is now 10.0.0.2 at t=12.0.
        http_now[0] = 4.0
        transport.client = ("10.0.0.1", 1111)
        assert (await client.get("/ping")).status_code == 200
        http_now[0] = 5.0
        transport.client = ("10.0.0.3", 1111)
        rejected = await client.get("/ping")

    assert rejected.status_code == 429
    assert rejected.headers["retry-after"] == "7"
