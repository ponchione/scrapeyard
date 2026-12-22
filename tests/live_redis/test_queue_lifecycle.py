"""Live Redis integration tests for the real queue and embedded arq worker."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from arq.connections import RedisSettings
from arq.constants import in_progress_key_prefix, job_key_prefix
from redis.exceptions import ConnectionError as RedisConnectionError

from scrapeyard.api.dependencies import (
    get_job_store,
    get_scheduler,
    get_webhook_dispatcher,
    get_worker_pool,
)
from scrapeyard.common.settings import get_settings
from scrapeyard.common.time import utc_now
from scrapeyard.engine.scraper import TargetResult
from scrapeyard.models.job import Job, JobStatus
from scrapeyard.queue.pool import QueueDeliveryState, WorkerPollStalled, WorkerPool
from scrapeyard.queue.reconciliation import reconcile_stale_queued_jobs
from scrapeyard.storage.database import get_db
from scrapeyard.webhook.payload import deterministic_delivery_id
from tests.factories import fetch_webhook_delivery


def _scrape_yaml(
    *,
    name: str = "async-scrape",
    mode: str | None = "async",
    url: str = "https://example.com",
    fetcher: str = "basic",
    schedule_enabled: bool | None = None,
    extra_top_level: str = "",
    extra_target: str = "",
) -> str:
    lines = ["project: live-redis", f"name: {name}"]
    if mode is not None:
        lines.extend([
            "execution:",
            f"  mode: {mode}",
            "  concurrency: 1",
            "  delay_between: 0",
            "  domain_rate_limit: 0",
        ])
    if schedule_enabled is not None:
        lines.extend([
            "schedule:",
            '  cron: "0 9 * * *"',
            '  timezone: "America/New_York"',
            f"  enabled: {str(schedule_enabled).lower()}",
        ])
    if extra_top_level:
        lines.append(extra_top_level.strip("\n"))
    lines.extend(["target:", f"  url: {url}", f"  fetcher: {fetcher}"])
    if extra_target:
        lines.append(extra_target.strip("\n"))
    lines.extend(["  selectors:", "    title: h1"])
    return "\n".join(lines) + "\n"


async def _await_terminal_status(client, job_id: str) -> str:
    for _ in range(60):
        response = await client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        status = response.json()["status"]
        if isinstance(status, str) and status in {"complete", "partial", "failed"}:
            return status
        await asyncio.sleep(0.05)
    pytest.fail(f"Timed out waiting for terminal job status for {job_id}")


@pytest.fixture()
def memory_admission(monkeypatch):
    """Re-enable memory admission, which the root conftest turns off.

    The worker pool reads the limit when it is built, so this must run before
    ``client``. Admission starts from a quiet cgroup, not the host's real one.
    """
    monkeypatch.setenv("SCRAPEYARD_WORKERS_MEMORY_LIMIT_MB", "4096")
    monkeypatch.setattr("scrapeyard.queue.memory._cgroup_memory", lambda _: [(100, 6000)])
    get_settings.cache_clear()


@pytest.mark.live_redis
async def test_atomic_admission_cap_replay_recovery_cancellation_and_draining(
    memory_admission, client, monkeypatch,
):
    settings = get_settings()
    monkeypatch.setattr(settings, "workers_max_accepted_runs", 3)
    pool, store = get_worker_pool(), get_job_store()
    assert pool._worker is not None and pool.redis is not None
    pool._worker.allow_pick_jobs = False
    pool._worker.poll_delay_s = 0.01
    released = asyncio.Event()
    calls = 0

    async def slow_scrape(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        await released.wait()
        return TargetResult(url="https://example.com", status="success", data=[{"title": "ok"}], pages_scraped=1)

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", slow_scrape)

    async def submit(key):
        return await client.post(
            "/scrape", content=_scrape_yaml(),
            headers={"content-type": "application/x-yaml", "Idempotency-Key": key},
        )

    try:
        scheduled = await client.post(
            "/jobs", content=_scrape_yaml(name="manual-schedule", mode=None, schedule_enabled=True),
            headers={"content-type": "application/x-yaml"},
        )
        assert scheduled.status_code == 201
        scheduled_id = scheduled.json()["job_id"]
        responses = await asyncio.gather(*(submit(f"logical-run-{i}") for i in range(20)))
        accepted = [(i, response.json()) for i, response in enumerate(responses) if response.status_code == 202]
        rejected = [i for i, response in enumerate(responses) if response.status_code == 503]
        assert len(accepted) == 3 and len(rejected) == 17
        assert all(responses[i].headers["Retry-After"] == "5" for i in rejected)
        without_key = await client.post(
            "/scrape", content=_scrape_yaml(), headers={"content-type": "application/x-yaml"},
        )
        assert without_key.status_code == 503
        async with get_db("jobs.db") as db:
            for table, count in (("jobs", 4), ("queued_run_snapshots", 3), ("scrape_idempotency", 3)):
                assert (await (await db.execute(f"SELECT COUNT(*) FROM {table}")).fetchone())[0] == count
        manual = await client.post(f"/jobs/{scheduled_id}/trigger")
        assert manual.status_code == 503 and manual.headers["Retry-After"] == "5"
        await get_scheduler()._run_scheduled_callback(scheduled_id)
        failed_schedule = await store.get_job(scheduled_id)
        assert failed_schedule.schedule_failure_code == "admission_backlog"
        assert failed_schedule.schedule_consecutive_failures == 1

        # Simulate a browser-heavy cgroup while the Python process stays small.
        monkeypatch.setattr("scrapeyard.queue.memory._cgroup_memory", lambda _: [(5000, 6000)])
        first_index, first = accepted[0]
        replay = await submit(f"logical-run-{first_index}")
        assert replay.status_code == 202
        assert replay.json()["job_id"] == first["job_id"]
        assert replay.json()["run_id"] == first["run_id"]

        await pool.redis.delete(f"{job_key_prefix}{first['run_id']}")
        await pool.redis.zrem(pool._priority_queues["normal"], first["run_id"])
        summary = await reconcile_stale_queued_jobs(
            job_store=store, worker_pool=pool,
            queued_claim_timeout_seconds=settings.workers_queued_claim_timeout_seconds,
            now=utc_now() + timedelta(seconds=settings.workers_queued_claim_timeout_seconds + 1),
        )
        assert summary.recovered == 1
        assert (await store.get_job(first["job_id"])).current_run_id == first["run_id"]
        assert await pool.queue_depths() == {"high": 0, "normal": 3, "low": 0}

        pool._worker.allow_pick_jobs = True
        cancelled = await client.post(f"/jobs/{accepted[-1][1]['job_id']}/cancel")
        assert cancelled.status_code == 204
        assert calls == 0
        memory_rejection = await submit(f"logical-run-{rejected[0]}")
        assert memory_rejection.status_code == 503
        async with get_db("jobs.db") as db:
            assert (await (await db.execute("SELECT COUNT(*) FROM scrape_idempotency")).fetchone())[0] == 3

        monkeypatch.setattr("scrapeyard.queue.memory._cgroup_memory", lambda _: [(100, 6000)])
        for _ in range(200):
            if calls == 2:
                break
            await asyncio.sleep(0.01)
        assert calls == 2  # Accepted work starts again when memory returns.
        retried = await submit(f"logical-run-{rejected[0]}")
        assert retried.status_code == 202
        assert (await submit("one-over-cap-while-running")).status_code == 503
        retried_replay = await submit(f"logical-run-{rejected[0]}")
        assert retried_replay.json()["run_id"] == retried.json()["run_id"]
        released.set()
        for job_id in (first["job_id"], accepted[1][1]["job_id"], retried.json()["job_id"]):
            assert await _await_terminal_status(client, job_id) == "complete"
        assert calls == 3
        next_job = await submit("next-after-drain")
        assert next_job.status_code == 202
        assert await _await_terminal_status(client, next_job.json()["job_id"]) == "complete"
        manual = await client.post(f"/jobs/{scheduled_id}/trigger")
        assert manual.status_code == 202
        assert await _await_terminal_status(client, scheduled_id) == "complete"
        await get_scheduler()._run_scheduled_callback(scheduled_id)
        assert await _await_terminal_status(client, scheduled_id) == "complete"
        assert (await store.get_job(scheduled_id)).schedule_failure_code is None
    finally:
        released.set()
        pool._worker.allow_pick_jobs = True


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_concurrent_idempotent_submissions_enqueue_one_real_redis_run(
    client,
    monkeypatch,
):
    pool = get_worker_pool()
    assert pool._worker is not None
    original_enqueue = pool.enqueue
    enqueue_calls = 0

    async def _counted_enqueue(*args, **kwargs):
        nonlocal enqueue_calls
        enqueue_calls += 1
        return await original_enqueue(*args, **kwargs)

    monkeypatch.setattr(pool, "enqueue", _counted_enqueue)
    pool._worker.allow_pick_jobs = False
    try:
        responses = await asyncio.gather(
            *(
                client.post(
                    "/scrape",
                    content=_scrape_yaml(),
                    headers={
                        "content-type": "application/x-yaml",
                        "Idempotency-Key": "live-concurrent-key",
                    },
                )
                for _ in range(20)
            )
        )
        payloads = [response.json() for response in responses]
        assert {response.status_code for response in responses} == {202}
        assert len({payload["job_id"] for payload in payloads}) == 1
        assert len({payload["run_id"] for payload in payloads}) == 1
        assert enqueue_calls == 1
        assert await pool.queue_depths() == {"high": 0, "normal": 1, "low": 0}
    finally:
        pool._worker.allow_pick_jobs = True


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_append_only_redis_payload_contains_identifiers_not_config_secrets(
    client,
):
    pool = get_worker_pool()
    assert pool._worker is not None
    assert pool.redis is not None
    pool._worker.allow_pick_jobs = False
    try:
        response = await client.post(
            "/scrape",
            content=_scrape_yaml(
                name="secret-payload",
                url="https://example.com/?token=target-query-sentinel",
                fetcher="dynamic",
                extra_target=(
                    "  proxy:\n"
                    "    url: http://user:proxy-password-sentinel@93.184.216.34:8080\n"
                    "  browser:\n"
                    "    extra_headers:\n"
                    "      Authorization: Bearer browser-authorization-sentinel"
                ),
                extra_top_level=(
                    "webhook:\n"
                    "  url: https://hooks.example.com/?token=webhook-query-sentinel\n"
                    "  headers:\n"
                    "    Authorization: Bearer webhook-header-sentinel"
                ),
            ),
            headers={"content-type": "application/x-yaml"},
        )
        assert response.status_code == 202
        body = response.json()
        payload = await pool.redis.get(f"{job_key_prefix}{body['run_id']}")
        assert payload is not None
        assert body["job_id"].encode() in payload
        assert body["run_id"].encode() in payload
        for sentinel in (
            b"target-query-sentinel",
            b"proxy-password-sentinel",
            b"browser-authorization-sentinel",
            b"webhook-query-sentinel",
            b"webhook-header-sentinel",
        ):
            assert sentinel not in payload

        append_only = await pool.redis.config_get("appendonly")
        append_only_value = append_only.get(
            "appendonly",
            append_only.get(b"appendonly"),
        )
        assert append_only_value in {"yes", b"yes"}
    finally:
        pool._worker.allow_pick_jobs = True


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_manual_scheduled_trigger_uses_real_redis_and_explicit_trigger(
    client,
    monkeypatch,
):
    async def _success(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "manual"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _success)
    created = await client.post(
        "/jobs",
        content=_scrape_yaml(name="manual-schedule", mode=None, schedule_enabled=False),
        headers={"content-type": "application/x-yaml"},
    )
    assert created.status_code == 201
    job_id = created.json()["job_id"]

    triggered = await client.post(f"/jobs/{job_id}/trigger")
    assert triggered.status_code == 202
    assert triggered.json()["trigger"] == "manual"
    await _await_terminal_status(client, job_id)
    detail = await client.get(f"/jobs/{job_id}")
    assert detail.status_code == 200
    assert detail.json()["runs"][0]["trigger"] == "manual"
    assert detail.json()["runs"][0]["config_hash"] == triggered.json()["config_hash"]


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_stale_sqlite_age_never_supersedes_present_redis_delivery(
    client,
):
    yaml = _scrape_yaml(name="manual-schedule", mode=None, schedule_enabled=True)
    created = await client.post(
        "/jobs",
        content=yaml,
        headers={"content-type": "application/x-yaml"},
    )
    assert created.status_code == 201
    job_id = created.json()["job_id"]
    store = get_job_store()
    pool = get_worker_pool()
    scheduler = get_scheduler()
    assert pool._worker is not None
    claim_timeout = get_settings().workers_queued_claim_timeout_seconds
    queued_at = utc_now() - timedelta(seconds=claim_timeout + 1)
    initial = await store.get_job(job_id)

    pool._worker.allow_pick_jobs = False
    try:
        queued = await store.queue_run(
            job_id,
            expected_status=initial.status.value,
            expected_run_id=None,
            new_run_id="run-old-present",
            new_trigger="scheduled",
            queued_at=queued_at,
            expected_config_yaml=initial.config_yaml,
        )
        assert queued is True
        await pool.enqueue(
            job_id,
            "normal",
            run_id="run-old-present",
            trigger="scheduled",
        )
        assert await pool.inspect_delivery("run-old-present") is QueueDeliveryState.queued

        assert await scheduler._trigger_job(job_id) is None
        manual = await client.post(f"/jobs/{job_id}/trigger")

        assert manual.status_code == 409
        summary = await reconcile_stale_queued_jobs(
            job_store=store,
            worker_pool=pool,
            queued_claim_timeout_seconds=claim_timeout,
        )
        assert (summary.inspected, summary.queue_present) == (1, 1)
        stored = await store.get_job(job_id)
        assert stored.current_run_id == "run-old-present"
        assert stored.updated_at == queued_at
        assert await pool.inspect_delivery("run-old-present") is QueueDeliveryState.queued
        assert await pool.queue_depths() == {"high": 0, "normal": 1, "low": 0}
    finally:
        pool._worker.allow_pick_jobs = True


async def _wait_until_complete(pool: WorkerPool, run_ids: list[str]) -> None:
    async with asyncio.timeout(10):
        for run_id in run_ids:
            while await pool.inspect_delivery(run_id) is not QueueDeliveryState.complete:
                await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_real_redis_priority_backlog_is_weighted_fifo_and_non_preemptive(
    live_app,
):
    """Exercise real Redis admission without making any network scrape."""

    del live_app
    settings = get_settings()
    started = asyncio.Event()
    release_running = asyncio.Event()
    seen: list[str] = []
    active = 0
    max_active = 0

    async def _record(job_id, *_args, **_kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        seen.append(job_id)
        try:
            if job_id == "normal-running":
                started.set()
                await release_running.wait()
        finally:
            active -= 1

    pool = WorkerPool(
        max_concurrent=1,
        max_browsers=1,
        memory_limit_mb=0,
        redis_settings=RedisSettings.from_dsn(settings.redis_dsn),
        queue_name=f"{settings.queue_name}:backlog",
        task_handler=_record,
    )
    await pool.start()
    assert pool._worker is not None
    pool._worker.poll_delay_s = 0.01
    pool._worker.allow_pick_jobs = False
    try:
        await pool.enqueue(
            "normal-running",
            "normal",
            run_id="priority-run-running",
        )
        pool._worker.allow_pick_jobs = True
        await asyncio.wait_for(started.wait(), timeout=2)

        run_ids: dict[str, str] = {}
        # Freeze the enqueue millisecond and reverse the run-id ordering so the
        # assertion proves FIFO scores rather than Redis's lexical tie-break.
        with patch(
            "scrapeyard.queue.pool.timestamp_ms",
            return_value=int(utc_now().timestamp() * 1000),
        ):
            for priority, names in (
                ("normal", ["normal-1", "normal-2", "normal-3"]),
                ("low", ["low-1", "low-2"]),
                ("high", [f"high-{index}" for index in range(8)]),
            ):
                for index, name in enumerate(names):
                    run_id = f"priority-run-{priority}-{99 - index:02d}"
                    run_ids[name] = run_id
                    await pool.enqueue(name, priority, run_id=run_id)

            await pool.enqueue(
                "must-not-run-duplicate",
                "low",
                run_id=run_ids["high-0"],
            )
        assert await pool.queue_depths() == {"high": 8, "normal": 3, "low": 2}
        for priority in ("high", "normal", "low"):
            assert (
                await pool.inspect_delivery(run_ids[f"{priority}-1"])
                is QueueDeliveryState.queued
            )

        # A later high cannot interrupt the handler already in progress.
        await asyncio.sleep(0.05)
        assert seen == ["normal-running"]
        release_running.set()

        await _wait_until_complete(pool, ["priority-run-running", *run_ids.values()])

        assert seen[:7] == [
            "normal-running",
            "high-0",
            "high-1",
            "high-2",
            "normal-1",
            "normal-2",
            "low-1",
        ]
        assert [name for name in seen if name.startswith("high-")] == [
            f"high-{index}" for index in range(8)
        ]
        assert [name for name in seen if name.startswith("normal-")] == [
            "normal-running",
            "normal-1",
            "normal-2",
            "normal-3",
        ]
        assert [name for name in seen if name.startswith("low-")] == [
            "low-1",
            "low-2",
        ]
        assert "must-not-run-duplicate" not in seen
        assert max_active == 1
        assert await pool.queue_depths() == {"high": 0, "normal": 0, "low": 0}
    finally:
        pool._worker.allow_pick_jobs = True
        release_running.set()
        await pool.stop()


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_real_redis_priority_backlog_refills_each_freed_worker_slot(
    live_app,
):
    """Keep parallel capacity full as controlled jobs finish one at a time."""

    del live_app
    settings = get_settings()
    initial_jobs = [f"initial-{index}" for index in range(4)]
    backlog_jobs = [f"backlog-{index}" for index in range(4)]
    job_names = [*initial_jobs, *backlog_jobs]
    started = {name: asyncio.Event() for name in job_names}
    releases = {name: asyncio.Event() for name in job_names}
    active = 0
    max_active = 0

    async def _controlled_job(job_id, *_args, **_kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        started[job_id].set()
        try:
            await releases[job_id].wait()
        finally:
            active -= 1

    pool = WorkerPool(
        max_concurrent=4,
        max_browsers=1,
        memory_limit_mb=0,
        redis_settings=RedisSettings.from_dsn(settings.redis_dsn),
        queue_name=f"{settings.queue_name}:parallel-refill",
        task_handler=_controlled_job,
    )
    await pool.start()
    assert pool._worker is not None
    pool._worker.poll_delay_s = 0.01
    pool._worker.allow_pick_jobs = False
    try:
        run_ids = [f"parallel-refill-{name}" for name in job_names]
        for name, run_id in zip(job_names, run_ids, strict=True):
            await pool.enqueue(name, "normal", run_id=run_id)
        pool._worker.allow_pick_jobs = True

        await asyncio.gather(
            *(asyncio.wait_for(started[name].wait(), timeout=2) for name in initial_jobs)
        )
        assert active == 4

        for completed, replacement in zip(initial_jobs, backlog_jobs, strict=True):
            releases[completed].set()
            await asyncio.wait_for(started[replacement].wait(), timeout=2)
            assert active == 4
            assert max_active == 4

        for release in releases.values():
            release.set()
        await _wait_until_complete(pool, run_ids)

        assert max_active == 4
        assert await pool.queue_depths() == {"high": 0, "normal": 0, "low": 0}
    finally:
        pool._worker.allow_pick_jobs = True
        for release in releases.values():
            release.set()
        await pool.stop()


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_queued_cancellation_is_acknowledged_while_every_worker_slot_is_busy(
    one_worker_slot,
    client,
    monkeypatch,
):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _scrape_target(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "the run that held the slot"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _scrape_target)
    pool = get_worker_pool()

    async def _submit() -> str:
        response = await client.post(
            "/scrape",
            content=_scrape_yaml(),
            headers={"content-type": "application/x-yaml"},
        )
        assert response.status_code == 202
        return response.json()["job_id"]

    running_job = await _submit()
    await asyncio.wait_for(started.wait(), timeout=10)
    queued_job = await _submit()
    queued = await get_job_store().get_job(queued_job)
    assert queued.current_run_id is not None
    assert await pool.inspect_delivery(queued.current_run_id) is QueueDeliveryState.queued

    # An abort the worker must acknowledge waited for a free slot, and the
    # API answered 504 after the cancellation grace for as long as the run
    # holding the slot lasted. (Cancelled from outside, arq's abort reports
    # success, so the wait here outlasts the grace.)
    cancelled = await asyncio.wait_for(
        client.post(f"/jobs/{queued_job}/cancel"),
        timeout=get_settings().workers_cancellation_grace_seconds + 10,
    )
    assert cancelled.status_code == 204
    assert (await get_job_store().get_job(queued_job)).status is JobStatus.cancelled
    assert await pool.inspect_delivery(queued.current_run_id) is QueueDeliveryState.missing

    release.set()
    assert await _await_terminal_status(client, running_job) == "complete"
    # The slot is free again and the cancelled delivery is not run.
    await asyncio.sleep(1)
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_async_scrape_lifecycle_uses_real_redis_queue(client, monkeypatch):
    async def _fake_scrape_target(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "Hello from Redis"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _fake_scrape_target)

    response = await client.post(
        "/scrape",
        content=_scrape_yaml(),
        headers={"content-type": "application/x-yaml"},
    )
    assert response.status_code == 202

    job_id = response.json()["job_id"]
    status = await _await_terminal_status(client, job_id)
    assert status == "complete"

    results_response = await client.get(f"/results/{job_id}")
    assert results_response.status_code == 200
    payload = results_response.json()
    assert payload["job_id"] == job_id
    assert "Hello from Redis" in json.dumps(payload["results"])


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_worker_that_loses_redis_asks_once_to_end_and_a_restart_runs_new_work(
    redis_relay, client, monkeypatch,
):
    started = asyncio.Event()
    release = asyncio.Event()

    async def _scrape_target(*_args, **_kwargs):
        started.set()
        await release.wait()
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "ran through the outage"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _scrape_target)
    first_pool = get_worker_pool()
    runner_exits = client._transport.app.state.live_runner_exits

    async def _submit() -> tuple[str, str]:
        response = await client.post(
            "/scrape",
            content=_scrape_yaml(),
            headers={"content-type": "application/x-yaml"},
        )
        assert response.status_code == 202
        return response.json()["job_id"], response.json()["run_id"]

    running_job, running_run = await _submit()
    await asyncio.wait_for(started.wait(), timeout=10)

    await redis_relay.cut()
    for _ in range(100):
        if runner_exits:
            break
        await asyncio.sleep(0.05)
    assert len(runner_exits) == 1
    assert isinstance(runner_exits[0], ConnectionError | RedisConnectionError)
    assert first_pool.background_ok is False
    # The run under way when Redis went away still finishes and records it,
    # but cannot tell Redis: its delivery stays marked in progress.
    release.set()
    assert await _await_terminal_status(client, running_job) == "complete"

    # The process's own shutdown, with Redis still away, must not fail: a
    # failed one keeps the instance guard and leaves the end to the deadline.
    await first_pool.stop(timeout=5)
    assert first_pool.shutdown_pending is False
    assert len(runner_exits) == 1

    # Redis comes back and the process is started again.
    await redis_relay.resume()
    get_worker_pool.cache_clear()
    second_pool = get_worker_pool()
    second_pool.on_runner_exit = runner_exits.append
    await second_pool.start()
    try:
        # One slot, so the delivery left in progress must have been released,
        # or nothing new would start before its key expired.
        assert not await second_pool.redis.exists(f"{in_progress_key_prefix}{running_run}")
        started.clear()
        new_job, _new_run = await _submit()
        assert await _await_terminal_status(client, new_job) == "complete"
        results = await client.get(f"/results/{new_job}")
        assert "ran through the outage" in json.dumps(results.json()["results"])
    finally:
        await second_pool.stop()
    assert len(runner_exits) == 1


@pytest.fixture()
def short_poll_stall(monkeypatch):
    """Count a poll as stalled after two seconds; ask for it before ``client``."""
    monkeypatch.setattr("scrapeyard.queue.pool._POLL_STALL_SECONDS", 2.0)
    return 2.0


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_worker_whose_redis_stops_answering_asks_once_to_end_and_a_restart_runs_new_work(
    redis_relay, short_poll_stall, client, monkeypatch,
):
    async def _scrape_target(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "ran after the stall"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _scrape_target)
    first_pool = get_worker_pool()
    runner_exits = client._transport.app.state.live_runner_exits
    assert first_pool.background_ok is True

    # Redis stops answering and closes nothing: the worker's poll waits on a
    # reply that does not come, and its runner stays alive.
    redis_relay.stall()
    stalled_at = asyncio.get_running_loop().time()
    for _ in range(200):
        if runner_exits:
            break
        await asyncio.sleep(0.05)
    waited = asyncio.get_running_loop().time() - stalled_at
    assert len(runner_exits) == 1
    assert isinstance(runner_exits[0], WorkerPollStalled)
    assert short_poll_stall <= waited < short_poll_stall * 3
    assert first_pool.background_ok is False
    assert "stalled" in (first_pool.background_detail or "")

    # The process's own shutdown, with Redis still not answering, must end
    # in time and not leave the stop pending.
    await first_pool.stop(timeout=5)
    assert first_pool.shutdown_pending is False
    assert len(runner_exits) == 1

    # Redis answers again and the process is started again.
    redis_relay.flow()
    get_worker_pool.cache_clear()
    second_pool = get_worker_pool()
    second_pool.on_runner_exit = runner_exits.append
    await second_pool.start()
    try:
        response = await client.post(
            "/scrape",
            content=_scrape_yaml(),
            headers={"content-type": "application/x-yaml"},
        )
        assert response.status_code == 202
        new_job = response.json()["job_id"]
        assert await _await_terminal_status(client, new_job) == "complete"
        results = await client.get(f"/results/{new_job}")
        assert "ran after the stall" in json.dumps(results.json()["results"])
    finally:
        await second_pool.stop()
    assert len(runner_exits) == 1


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_a_redis_stall_during_a_run_records_it_failed_and_the_stop_completes(
    redis_relay, short_poll_stall, client, monkeypatch,
):
    # TD-107: the run's handler records it failed, then arq waits, shielded,
    # to write its result to the Redis that does not answer.
    started = asyncio.Event()

    async def _scrape_target(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _scrape_target)
    pool = get_worker_pool()
    runner_exits = client._transport.app.state.live_runner_exits
    response = await client.post(
        "/scrape",
        content=_scrape_yaml(),
        headers={"content-type": "application/x-yaml"},
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    await asyncio.wait_for(started.wait(), timeout=10)

    redis_relay.stall()
    try:
        for _ in range(200):
            if runner_exits:
                break
            await asyncio.sleep(0.05)
        assert len(runner_exits) == 1
        assert isinstance(runner_exits[0], WorkerPollStalled)

        await pool.stop(timeout=5)

        assert pool.shutdown_pending is False
        job = await get_job_store().get_job(job_id)
        assert job.status is JobStatus.failed
    finally:
        redis_relay.flow()


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_sync_scrape_waits_for_real_redis_completion(client, monkeypatch):
    async def _fake_scrape_target(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "Sync Redis"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _fake_scrape_target)

    response = await client.post(
        "/scrape",
        content=_scrape_yaml(name="sync-scrape", mode="sync"),
        headers={"content-type": "application/x-yaml"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "complete"
    assert "Sync Redis" in json.dumps(payload["results"])


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_real_arq_worker_finalization_creates_deterministic_intent(
    client,
    monkeypatch,
):
    async def _fake_scrape_target(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "Durable Redis intent"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _fake_scrape_target)
    pool = get_worker_pool()
    assert pool.redis is not None
    assert pool._worker is not None
    # Keep this lane focused on real arq finalization rather than external HTTP.
    get_webhook_dispatcher()._stopping = True

    response = await client.post(
        "/scrape",
        content=_scrape_yaml(
            name="webhook-scrape",
            extra_top_level="webhook:\n  url: https://hooks.example.com/live-redis\n  on: [complete]",
        ),
        headers={"content-type": "application/x-yaml"},
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    assert await _await_terminal_status(client, job_id) == "complete"
    job = await get_job_store().get_job(job_id)
    assert job.current_run_id is not None

    delivery_id = deterministic_delivery_id(
        job_id=job_id,
        run_id=job.current_run_id,
        event="job.complete",
    )
    delivery = await fetch_webhook_delivery(delivery_id)
    assert delivery is not None
    assert delivery.payload["delivery_id"] == delivery_id
    assert delivery.run_id == job.current_run_id


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_failed_scrape_records_errors_through_real_redis_queue(client, monkeypatch):
    async def _failing_scrape_target(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="failed",
            data=[],
            errors=["redis lane boom"],
            pages_scraped=0,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _failing_scrape_target)

    response = await client.post(
        "/scrape",
        content=_scrape_yaml(),
        headers={"content-type": "application/x-yaml"},
    )
    assert response.status_code == 202

    job_id = response.json()["job_id"]
    status = await _await_terminal_status(client, job_id)
    assert status == "failed"

    errors_response = await client.get(f"/errors?job_id={job_id}")
    assert errors_response.status_code == 200
    errors = errors_response.json()
    assert any(error["error_message"] == "redis lane boom" for error in errors)


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_delivery_inspection_reports_real_arq_present_and_missing(live_app):
    pool = get_worker_pool()
    redis = pool.redis
    assert redis is not None
    assert pool._worker is not None
    settings = get_settings()
    run_id = "run-live-inspection"

    queued = await redis.enqueue_job(
        "scrape_job",
        "job-live-inspection",
        _scrape_yaml(),
        run_id,
        _job_id=run_id,
        _queue_name=settings.queue_name,
        _defer_by=60,
    )
    assert queued is not None
    assert await pool.inspect_delivery(run_id) is QueueDeliveryState.deferred

    await redis.delete(f"arq:job:{run_id}")
    await redis.zrem(settings.queue_name, run_id)

    assert await pool.inspect_delivery(run_id) is QueueDeliveryState.missing


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_missing_delivery_recovery_runs_through_real_arq_worker(
    live_app,
    monkeypatch,
):
    async def _fake_scrape_target(*_args, **_kwargs):
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "Recovered through Redis"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _fake_scrape_target)
    pool = get_worker_pool()
    assert pool.redis is not None
    assert pool._worker is not None
    store = get_job_store()
    now = utc_now()
    run_id = "run-live-recovered"
    job_id = "job-live-recovered"
    await store.save_job(
        Job(
            job_id=job_id,
            project="live-redis",
            name="recovered-delivery",
            status=JobStatus.queued,
            config_yaml=_scrape_yaml(),
            updated_at=now - timedelta(seconds=2),
            current_run_id=run_id,
        )
    )
    # A sorted-set orphan without its arq payload is non-executable. Recovery
    # must replace it with the original run ID instead of treating membership
    # alone as duplicate delivery evidence.
    await pool.redis.zadd(
        f"{get_settings().queue_name}:priority:normal",
        {run_id: 1},
    )
    assert await pool.inspect_delivery(run_id) is QueueDeliveryState.missing

    summary = await reconcile_stale_queued_jobs(
        job_store=store,
        worker_pool=pool,
        queued_claim_timeout_seconds=1,
        now=now,
    )

    assert summary.recovered == 1
    for _ in range(60):
        job = await store.get_job(job_id)
        if job.status in {JobStatus.complete, JobStatus.partial, JobStatus.failed}:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("Recovered delivery did not finish through the real arq worker")

    assert job.status == JobStatus.complete
    assert job.current_run_id == run_id
    runs = await store.get_job_runs(job_id)
    assert [run.run_id for run in runs] == [run_id]
    assert await pool.inspect_delivery(run_id) is QueueDeliveryState.complete

    repeated = await reconcile_stale_queued_jobs(
        job_store=store,
        worker_pool=pool,
        queued_claim_timeout_seconds=1,
        now=now,
    )
    assert repeated.inspected == 0


@pytest.mark.asyncio
@pytest.mark.live_redis
async def test_expired_priority_payload_is_not_admitted_and_run_is_repaired(
    client,
    monkeypatch,
):
    calls = 0

    async def _success(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return TargetResult(
            url="https://example.com",
            status="success",
            data=[{"title": "repaired"}],
            pages_scraped=1,
        )

    monkeypatch.setattr("scrapeyard.queue.worker.scrape_target", _success)
    pool = get_worker_pool()
    store = get_job_store()
    assert pool.redis is not None
    assert pool._worker is not None
    original_ttl_ms = pool._payload_ttl_ms
    pool._payload_ttl_ms = 50
    pool._worker.allow_pick_jobs = False
    try:
        response = await client.post(
            "/scrape",
            content=_scrape_yaml(),
            headers={"content-type": "application/x-yaml"},
        )
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        run_id = response.json()["run_id"]
        priority_queue = f"{get_settings().queue_name}:priority:normal"

        for _ in range(100):
            if not await pool.redis.exists(f"arq:job:{run_id}"):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("Short-lived arq payload did not expire")
        assert await pool.redis.zscore(priority_queue, run_id) is not None

        admitted = await pool._worker._admit_one()

        assert admitted is False
        assert await pool.redis.zscore(priority_queue, run_id) is None
        assert calls == 0
        assert (await store.get_job(job_id)).status is JobStatus.queued

        pool._payload_ttl_ms = original_ttl_ms
        summary = await reconcile_stale_queued_jobs(
            job_store=store,
            worker_pool=pool,
            queued_claim_timeout_seconds=1,
            now=utc_now() + timedelta(seconds=2),
        )
        assert summary.recovered == 1
        pool._worker.allow_pick_jobs = True
        assert await _await_terminal_status(client, job_id) == "complete"
        assert calls == 1
    finally:
        pool._payload_ttl_ms = original_ttl_ms
        pool._worker.allow_pick_jobs = True
