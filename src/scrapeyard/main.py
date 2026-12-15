"""FastAPI application entry point."""
import asyncio
import logging
import shutil
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from scrapeyard import __version__
from scrapeyard.api.auth import AuthScope, authorize_request, parse_api_credentials
from scrapeyard.api.dependencies import (
    RuntimeServices,
    build_runtime_services,
    close_webhook_dispatcher,
    get_error_store,
    get_job_store,
    get_result_response_thread_pool,
    get_result_store,
    get_run_thread_pool,
    get_worker_pool,
    init_domain_guard,
    init_rate_limiter,
)
from scrapeyard.api.middleware import (
    APIKeyAuthMiddleware,
    APIVersionHeaderMiddleware,
    HostHeaderMiddleware,
    MetricsMiddleware,
    RateLimitMiddleware,
    RequestSizeLimitMiddleware,
)
from scrapeyard.api.response_models import (
    ERROR_RESPONSES,
    ErrorEnvelope,
    HealthResponse,
    LivenessResponse,
)
from scrapeyard.api.response_utils import error_content
from scrapeyard.api.result_responses import ResultResponseSizeExceeded
from scrapeyard.api.routes import router
from scrapeyard.common.async_tools import (
    AwaitableCancelled,
    MonotonicDeadline,
    consume_result_when_done,
    shield,
)
from scrapeyard.common.logging import setup_logging
from scrapeyard.common.settings import get_settings
from scrapeyard.common.time import utc_now
from scrapeyard.engine.url_guard import redact_userinfo_in_text
from scrapeyard.queue.memory import freeze_startup_heap, memory_headroom_mb, thaw_startup_heap
from scrapeyard.queue.reconciliation import (
    reconcile_stale_queued_jobs,
    start_queued_reconciliation_loop,
)
from scrapeyard.queue.running_reconciliation import (
    start_running_reconciliation_loop,
)
from scrapeyard.queue.terminal_reconciliation import (
    reconcile_terminal_webhook_intents,
)
from scrapeyard.runtime.background import BackgroundLoopMonitor
from scrapeyard.runtime.egress import attest_connected_ip_policy
from scrapeyard.runtime.health import (
    HealthCache,
    ProbeResult,
    ProjectSummary,
    SingleFlightSyncProbe,
    probe_background_service,
    probe_disk,
    probe_redis,
    probe_result_storage,
    probe_sqlite,
)
from scrapeyard.runtime.instance_guard import (
    SingleInstanceLock,
    instance_identity,
    instance_lock_path,
    validate_single_process_configuration,
)
from scrapeyard.runtime.metrics import (
    ACTIVE_WORK,
    BACKGROUND_TASK,
    DISK_FREE_BYTES,
    METRICS_REFRESH_DURATION,
    METRICS_REFRESH_FAILURES,
    QUEUE_DEPTH,
    QUEUE_OLDEST_AGE,
    WEBHOOK_BACKLOG,
    WEBHOOK_OLDEST_AGE,
    WORK_CAPACITY,
    render_metrics,
    set_cleanup_backlog,
)
from scrapeyard.runtime.process_exit import end_process
from scrapeyard.runtime.stop_signal import StopSignalHook
from scrapeyard.storage.cleanup import start_cleanup_loop
from scrapeyard.storage.database import close_db, init_db
from scrapeyard.storage.secret_envelope import (
    EncryptionKeyring,
    SecretKeyConfigurationError,
    migrate_persisted_secrets,
)

_health = HealthCache(get_job_store)
logger = logging.getLogger(__name__)

# How often shutdown rechecks whether lingering thread work has finished.
_THREAD_QUIESCE_POLL_SECONDS = 0.05
# How much longer than the shutdown grace a process that lost its worker is
# given to end by itself; with the default grace, Compose's stop period.
_END_PROCESS_MARGIN_SECONDS = 10.0
_metrics_refresh_lock = asyncio.Lock()
_metrics_refreshed_at = float("-inf")
_readiness_probe_executor = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="scrapeyard-readiness",
)
_readiness_probe_executor_closed = False
_result_storage_probe: SingleFlightSyncProbe[ProbeResult] = SingleFlightSyncProbe(
    _readiness_probe_executor
)
_disk_probe: SingleFlightSyncProbe[ProbeResult] = SingleFlightSyncProbe(
    _readiness_probe_executor
)
_metrics_disk_probe: SingleFlightSyncProbe[Any] = SingleFlightSyncProbe(
    _readiness_probe_executor
)
_metrics_memory_probe: SingleFlightSyncProbe[float] = SingleFlightSyncProbe(
    _readiness_probe_executor
)


def _ensure_readiness_probe_executor() -> ThreadPoolExecutor:
    global _readiness_probe_executor, _readiness_probe_executor_closed
    global _result_storage_probe, _disk_probe, _metrics_disk_probe, _metrics_memory_probe
    if _readiness_probe_executor_closed:
        _readiness_probe_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="scrapeyard-readiness",
        )
        _result_storage_probe = SingleFlightSyncProbe(_readiness_probe_executor)
        _disk_probe = SingleFlightSyncProbe(_readiness_probe_executor)
        _metrics_disk_probe = SingleFlightSyncProbe(_readiness_probe_executor)
        _metrics_memory_probe = SingleFlightSyncProbe(_readiness_probe_executor)
        _readiness_probe_executor_closed = False
    return _readiness_probe_executor


def _shutdown_readiness_probe_executor() -> None:
    global _readiness_probe_executor_closed
    if _readiness_probe_executor_closed:
        return
    _readiness_probe_executor.shutdown(wait=False, cancel_futures=True)
    _readiness_probe_executor_closed = True


async def _recover_stale_running_jobs() -> None:
    """Fail stale running jobs/runs before workers and scheduler start."""
    settings = get_settings()
    recovered_at = utc_now()
    cutoff = recovered_at - timedelta(
        seconds=settings.workers_running_heartbeat_timeout_seconds
    )
    recoveries = await get_job_store().recover_stale_running_jobs(
        cutoff,
        recovered_at,
        limit=settings.workers_running_reconciliation_batch_size,
    )
    for recovery in recoveries:
        logger.warning(
            "Recovered running state job_id=%s run_id=%s last_heartbeat=%s "
            "timeout_seconds=%s recovery_action=%s",
            recovery.job_id,
            recovery.run_id,
            (
                recovery.last_heartbeat_at.isoformat()
                if recovery.last_heartbeat_at is not None
                else None
            ),
            settings.workers_running_heartbeat_timeout_seconds,
            recovery.action,
        )


def _ensure_runtime_directories() -> None:
    settings = get_settings()
    for path in (settings.storage_results_dir, settings.adaptive_dir):
        Path(path).mkdir(parents=True, exist_ok=True)


def _end_process_after_worker_loss(error: BaseException | None) -> None:
    # A process whose worker has ended answers submissions and never runs
    # them. Ending it lets the container's restart policy start it again
    # through the start every deployment takes: the policy attestation, and
    # reconciliation of the runs it left queued or running.
    end_process(
        "the embedded worker ended"
        + ("" if error is None else f" ({type(error).__name__})"),
        deadline_seconds=(
            get_settings().workers_shutdown_grace_seconds
            + _END_PROCESS_MARGIN_SECONDS
        ),
    )


def _assign_runtime_services(app: FastAPI, services: RuntimeServices) -> None:
    app.state.worker_pool = services.worker_pool
    app.state.scheduler = services.scheduler
    app.state.webhook_dispatcher = services.webhook_dispatcher
    app.state.webhook_outbox_store = services.webhook_outbox_store


async def _startup_runtime_services(app: FastAPI) -> None:
    settings = get_settings()
    services = build_runtime_services()
    _assign_runtime_services(app, services)
    await reconcile_terminal_webhook_intents(
        job_store=get_job_store(),
        result_store=services.result_store,
    )
    await services.webhook_dispatcher.startup()
    services.worker_pool.on_runner_exit = _end_process_after_worker_loss
    await services.worker_pool.start()
    stop_hook = StopSignalHook(services.worker_pool.stop_taking_runs)
    stop_hook.install()
    app.state.stop_signal_hook = stop_hook
    init_rate_limiter(redis=services.worker_pool.redis)
    init_domain_guard(redis=services.worker_pool.redis)
    running_monitor = BackgroundLoopMonitor(
        "running_reconciliation",
        interval_seconds=settings.workers_running_reconciliation_interval_seconds,
    )
    running_monitor.record_success()
    app.state.running_reconciliation_monitor = running_monitor
    queued_monitor = BackgroundLoopMonitor(
        "queued_reconciliation",
        interval_seconds=settings.workers_queued_reconciliation_interval_seconds,
    )
    app.state.queued_reconciliation = await reconcile_stale_queued_jobs(
        job_store=get_job_store(),
        worker_pool=services.worker_pool,
        queued_claim_timeout_seconds=(
            settings.workers_queued_claim_timeout_seconds
        ),
        batch_size=settings.workers_queued_reconciliation_batch_size,
    )
    queued_monitor.record_success()
    app.state.queued_reconciliation_monitor = queued_monitor
    app.state.running_reconciliation_task = start_running_reconciliation_loop(
        job_store=get_job_store(),
        result_store=services.result_store,
        heartbeat_timeout_seconds=settings.workers_running_heartbeat_timeout_seconds,
        interval_seconds=settings.workers_running_reconciliation_interval_seconds,
        batch_size=settings.workers_running_reconciliation_batch_size,
        webhook_notifier=services.webhook_dispatcher,
        monitor=running_monitor,
    )
    app.state.queued_reconciliation_task = start_queued_reconciliation_loop(
        job_store=get_job_store(),
        worker_pool=services.worker_pool,
        queued_claim_timeout_seconds=(
            settings.workers_queued_claim_timeout_seconds
        ),
        interval_seconds=(
            settings.workers_queued_reconciliation_interval_seconds
        ),
        batch_size=settings.workers_queued_reconciliation_batch_size,
        monitor=queued_monitor,
    )
    await services.scheduler.start()
    cleanup_monitor = BackgroundLoopMonitor(
        "cleanup",
        interval_seconds=settings.storage_cleanup_interval_seconds,
    )
    app.state.cleanup_monitor = cleanup_monitor
    app.state.cleanup_task = start_cleanup_loop(
        services.result_store,
        services.webhook_outbox_store,
        interval_hours=get_settings().storage_cleanup_interval_seconds / 3600,
        job_store=get_job_store(),
        error_store=get_error_store(),
        monitor=cleanup_monitor,
    )


def _shutdown_grace_left(grace_seconds: float, stop_requested_at: float | None) -> float:
    """Count the shutdown grace from the stop's signal, as Compose's stop period does.

    The server waits for its requests in flight before the application's
    shutdown starts; that wait comes off the grace.
    """
    if stop_requested_at is None:
        return grace_seconds
    waited = max(0.0, time.monotonic() - stop_requested_at)
    logger.info(
        "Application shutdown starting %.1fs after the stop signal; "
        "the worker has polled for no run since",
        waited,
    )
    return max(0.0, grace_seconds - waited)


async def _shutdown_runtime_services(
    app: FastAPI,
    *,
    shutdown_grace_seconds: float,
) -> None:
    app.state.shutdown_pending = False
    deadline = MonotonicDeadline(shutdown_grace_seconds)
    failures: list[tuple[str, Exception]] = []

    def remaining() -> float:
        value = deadline.remaining
        return 0.0 if value is None else value

    def record_failure(phase: str, exc: Exception) -> None:
        failures.append((phase, exc))
        logger.exception("Runtime shutdown phase failed phase=%s", phase)

    def retain_shared_services(phases: list[str]) -> None:
        app.state.shutdown_pending = True
        joined = ", ".join(dict.fromkeys(phases))
        error = RuntimeError(
            f"Runtime shutdown failed for phase(s): {joined}; "
            "shared services retained for live owned tasks"
        )
        raise error from (failures[0][1] if failures else None)

    background_tasks = (
        ("cleanup", getattr(app.state, "cleanup_task", None)),
        (
            "queued_reconciliation",
            getattr(app.state, "queued_reconciliation_task", None),
        ),
        (
            "running_reconciliation",
            getattr(app.state, "running_reconciliation_task", None),
        ),
    )
    for phase, task in background_tasks:
        if task is None:
            continue
        task.cancel()
        try:
            await deadline.run(task)
        except AwaitableCancelled:
            pass
        except TimeoutError as exc:
            record_failure(phase, exc)
        except Exception as exc:
            record_failure(phase, exc)
    scheduler = getattr(app.state, "scheduler", None)
    if scheduler is not None:
        try:
            scheduler.shutdown()
        except Exception as exc:
            record_failure("scheduler", exc)
    worker_pool = getattr(app.state, "worker_pool", None)
    if worker_pool is not None:
        try:
            await worker_pool.stop(timeout=remaining())
        except Exception as exc:
            record_failure("worker", exc)

    live_owned_phases = [
        phase
        for phase, task in background_tasks
        if task is not None
        and callable(getattr(task, "done", None))
        and not task.done()
    ]
    if worker_pool is not None and bool(
        getattr(worker_pool, "shutdown_pending", False)
    ):
        live_owned_phases.append("worker")
    thread_pools = [
        (phase, factory)
        for phase, factory in (
            ("run_threads", get_run_thread_pool),
            ("result_response_threads", get_result_response_thread_pool),
        )
        if factory.cache_info().currsize
    ]
    if live_owned_phases:
        live_owned_phases.extend(phase for phase, factory in thread_pools if factory().active)
        retain_shared_services(live_owned_phases)

    try:
        await close_webhook_dispatcher(timeout=remaining())
    except Exception as exc:
        record_failure("webhook", exc)

    webhook_dispatcher = getattr(app.state, "webhook_dispatcher", None)
    if bool(getattr(webhook_dispatcher, "shutdown_pending", False)):
        retain_shared_services(["webhook"])

    database_close_task = asyncio.create_task(
        close_db(),
        name="scrapeyard-database-close",
    )
    app.state.database_close_task = database_close_task
    try:
        await deadline.run(database_close_task)
    except Exception as exc:
        record_failure("database", exc)
    if not database_close_task.done():
        retain_shared_services(["database"])
    app.state.database_close_task = None

    # Thread work (DNS checks, parsing, page-cache files, result rendering)
    # uses neither the stores nor the dispatcher, so both are closed above even
    # while it runs. A thread can't be cancelled; it gets the rest of the grace.
    while any(factory().active for _phase, factory in thread_pools) and remaining() > 0:
        await asyncio.sleep(min(_THREAD_QUIESCE_POLL_SECONDS, remaining()))
    lingering_threads: list[str] = []
    for phase, factory in thread_pools:
        if factory().active:
            lingering_threads.append(phase)
        else:
            factory().shutdown()
            factory.cache_clear()
    if lingering_threads:
        app.state.shutdown_pending = True
        phases = ", ".join([*(phase for phase, _exc in failures), *lingering_threads])
        raise RuntimeError(
            f"Runtime shutdown failed for phase(s): {phases}; "
            "thread work outlived the grace after the stores closed"
        ) from (failures[0][1] if failures else None)
    if failures:
        phases = ", ".join(phase for phase, _exc in failures)
        raise RuntimeError(f"Runtime shutdown failed for phase(s): {phases}") from failures[0][1]


def _runtime_shutdown_pending(app: FastAPI) -> bool:
    """Return whether any application-owned work still holds runtime resources."""

    if bool(getattr(app.state, "shutdown_pending", False)):
        return True
    worker_pool = getattr(app.state, "worker_pool", None)
    if bool(getattr(worker_pool, "shutdown_pending", False)):
        return True
    webhook_dispatcher = getattr(app.state, "webhook_dispatcher", None)
    if bool(getattr(webhook_dispatcher, "shutdown_pending", False)):
        return True
    for name in (
        "cleanup_task",
        "queued_reconciliation_task",
        "running_reconciliation_task",
        "database_close_task",
    ):
        task = getattr(app.state, name, None)
        if (
            task is not None
            and callable(getattr(task, "done", None))
            and not task.done()
        ):
            return True
    return False


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Orchestrate startup and shutdown in dependency order."""
    _health.mark_started()

    settings = get_settings()
    setup_logging(settings.log_dir, settings.log_level)
    validate_single_process_configuration(arguments=sys.argv[1:])
    if getattr(settings, "untrusted_submissions", False) and not settings.parsed_allowed_hosts():
        logger.warning(
            "SCRAPEYARD_ALLOWED_HOSTS is empty: a page whose name rebinds to this "
            "container's own addresses can have a browser read the API "
            "(docs/DEPLOYMENT.md#egress)"
        )
    identity = instance_identity(
        db_dir=settings.db_dir,
        queue_name=settings.queue_name,
        redis_dsn=settings.redis_dsn,
    )
    instance_lock = SingleInstanceLock(instance_lock_path(settings.db_dir), identity)
    instance_lock.acquire()
    app.state.instance_lock = instance_lock
    logger.info(
        "Acquired single-instance guard path=%s queue=%s redis=%s",
        instance_lock.path,
        identity.queue_name,
        identity.redis,
    )
    if getattr(settings, "qualification_mode", False):
        logger.critical(
            "LOCAL DESTRUCTIVE QUALIFICATION MODE ENABLED crash_point=%s "
            "remote_trigger_available=false",
            getattr(settings, "qualification_crash_point", "") or "none",
        )
    try:
        _ensure_readiness_probe_executor()
        # Validate write capability even when every durable table is empty.
        EncryptionKeyring.from_settings(required=True)
        await init_db(settings.db_dir)
        await attest_connected_ip_policy(settings)
        await migrate_persisted_secrets()
        _ensure_runtime_directories()
        await _recover_stale_running_jobs()
        await _startup_runtime_services(app)
        freeze_startup_heap()

        yield
    finally:
        thaw_startup_heap()
        stop_hook: StopSignalHook | None = getattr(app.state, "stop_signal_hook", None)
        if stop_hook is not None:
            stop_hook.restore()
        release_instance_lock = True
        try:
            await _shutdown_runtime_services(
                app,
                shutdown_grace_seconds=_shutdown_grace_left(
                    settings.workers_shutdown_grace_seconds,
                    None if stop_hook is None else stop_hook.requested_at,
                ),
            )
        except BaseException:
            release_instance_lock = not _runtime_shutdown_pending(app)
            raise
        finally:
            _shutdown_readiness_probe_executor()
            if release_instance_lock:
                instance_lock.release()
                app.state.instance_lock = None
                logger.info("Released single-instance guard path=%s", instance_lock.path)
            else:
                logger.critical(
                    "Retaining single-instance guard for unresolved runtime shutdown path=%s",
                    instance_lock.path,
                )


app = FastAPI(
    title="Scrapeyard",
    description="Config-driven web scraping microservice",
    version=__version__,
    lifespan=lifespan,
    # Served, they answered any valid credential, a health-detail one too.
    # docs/API.md documents the API; app.openapi() still builds the schema.
    openapi_url=None,
    docs_url=None,
    redoc_url=None,
)


@app.exception_handler(SecretKeyConfigurationError)
async def _secret_key_configuration_error_handler(
    _request: Request,
    _exc: SecretKeyConfigurationError,
) -> JSONResponse:
    """Keep a post-start keyring failure sanitized and explicitly unavailable."""

    logger.error("Encryption key configuration became invalid after startup")
    return JSONResponse(
        status_code=503,
        content=error_content(503, "Service encryption configuration is unavailable"),
    )

_settings_for_middleware = get_settings()
_credentials_for_middleware = parse_api_credentials(
    _settings_for_middleware.api_credentials,
    legacy_keys=_settings_for_middleware.parsed_api_keys(),
)
# Order matters: last add_middleware() call becomes outermost. We want the
# size-limit guard to run first so oversized payloads never reach rate limiting,
# auth, or the router. Rate limiting then protects auth/router parsing and queue
# enqueue paths from bursts.
app.add_middleware(
    APIKeyAuthMiddleware,
    credentials=_credentials_for_middleware,
    exempt_paths={"/health", "/health/live"},
)
app.add_middleware(
    RateLimitMiddleware,
    requests=_settings_for_middleware.rate_limit_requests,
    window_seconds=_settings_for_middleware.rate_limit_window_seconds,
    max_keys=_settings_for_middleware.rate_limit_max_keys,
    credentials=_credentials_for_middleware,
    exempt_paths={"/health", "/health/live"},
)
app.add_middleware(
    RequestSizeLimitMiddleware,
    max_bytes=_settings_for_middleware.max_request_bytes,
)
app.add_middleware(APIVersionHeaderMiddleware, version="1")
app.add_middleware(MetricsMiddleware)
# Outermost: a request for a host the deployment does not name reaches nothing.
app.add_middleware(
    HostHeaderMiddleware,
    allowed_hosts=_settings_for_middleware.parsed_allowed_hosts(),
)

app.include_router(router)


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_content(exc.status_code, message),
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    _request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    details = [
        {
            "location": list(error.get("loc", ())),
            "message": str(error.get("msg", "Invalid value")),
            "type": str(error.get("type", "validation_error")),
        }
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content=error_content(
            422,
            "Request validation failed",
            code="validation_error",
            details=details,
        ),
    )


@app.exception_handler(ClientDisconnect)
async def client_disconnect_exception_handler(
    request: Request,
    _exc: ClientDisconnect,
) -> Response:
    """Handle client disconnects cleanly without 5xx metrics or error tracebacks."""
    logger.info(
        "Client disconnected method=%s path=%s",
        request.method,
        request.url.path,
    )
    return Response(status_code=499)


@app.exception_handler(ResultResponseSizeExceeded)
async def result_response_size_exceeded_handler(
    _request: Request,
    _exc: ResultResponseSizeExceeded,
) -> JSONResponse:
    """Return the public JSON error envelope when a result exceeds the size ceiling."""
    return JSONResponse(
        status_code=500,
        content=error_content(500, "Result response exceeds the configured response size ceiling"),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Return the public JSON contract without exposing internal exception text."""
    logger.error(
        "Unhandled API exception method=%s path=%s error_type=%s",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        status_code=500,
        content=error_content(500, "Internal server error"),
        # Starlette's outer error middleware sends this response outside the
        # user-middleware stack. The version middleware deduplicates the field
        # whenever a response does traverse that stack.
        headers={"X-Scrapeyard-API-Version": "1"},
    )


async def _timed_async_probe(
    name: str,
    awaitable: Awaitable[ProbeResult],
    timeout: float,
) -> ProbeResult:
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except TimeoutError:
        return ProbeResult(False, f"{name} probe timed out after {timeout:g}s")
    except Exception as exc:
        return ProbeResult(False, f"{name} probe failed: {type(exc).__name__}")


async def _timed_sync_probe(
    name: str,
    function: Callable[[], ProbeResult],
    timeout: float,
    single_flight: SingleFlightSyncProbe[ProbeResult],
) -> ProbeResult:
    probe = asyncio.wrap_future(single_flight.submit(function))
    # The probe outlives a response that timed out or was cancelled.
    consume_result_when_done(probe)
    try:
        return await asyncio.wait_for(shield(probe), timeout=timeout)
    except TimeoutError:
        logger.warning(
            "%s readiness probe is still running after the %.3fs response timeout",
            name,
            timeout,
        )
        return ProbeResult(False, f"{name} probe timed out after {timeout:g}s")
    except Exception as exc:
        return ProbeResult(False, f"{name} probe failed: {type(exc).__name__}")


async def _project_summary_readiness_probe(
    *,
    enabled: bool,
    timeout: float,
) -> tuple[ProjectSummary, ProbeResult]:
    if not enabled:
        return {}, ProbeResult(True)
    try:
        return await _health.project_summary(timeout=timeout), ProbeResult(True)
    except TimeoutError:
        return (
            _health.cached_project_summary,
            ProbeResult(False, f"project summary probe timed out after {timeout:g}s"),
        )
    except Exception as exc:
        return (
            _health.cached_project_summary,
            ProbeResult(False, f"project summary probe failed: {type(exc).__name__}"),
        )


async def _queue_depth_readiness_probe(
    pool: Any,
    timeout: float,
) -> tuple[dict[str, int | None], ProbeResult]:
    unavailable: dict[str, int | None] = {
        "high": None,
        "normal": None,
        "low": None,
    }
    try:
        depths = cast(
            dict[str, int | None],
            await asyncio.wait_for(pool.queue_depths(), timeout=timeout),
        )
    except TimeoutError:
        return (
            unavailable,
            ProbeResult(False, f"redis queue depth probe timed out after {timeout:g}s"),
        )
    except Exception as exc:
        return unavailable, ProbeResult(
            False,
            f"redis queue depth probe failed: {redact_userinfo_in_text(str(exc))}",
        )
    return depths, ProbeResult(True)


def _background_probes() -> dict[str, ProbeResult]:
    return {
        "worker": probe_background_service(
            "worker", getattr(app.state, "worker_pool", None)
        ),
        "scheduler": probe_background_service(
            "scheduler", getattr(app.state, "scheduler", None)
        ),
        "cleanup": probe_background_service(
            "cleanup", getattr(app.state, "cleanup_monitor", None)
        ),
        "webhook": probe_background_service(
            "webhook", getattr(app.state, "webhook_dispatcher", None)
        ),
        "queued_reconciliation": probe_background_service(
            "queued_reconciliation",
            getattr(app.state, "queued_reconciliation_monitor", None),
        ),
        "running_reconciliation": probe_background_service(
            "running_reconciliation",
            getattr(app.state, "running_reconciliation_monitor", None),
        ),
    }


async def health(
    *,
    allowed_projects: frozenset[str] | None = None,
) -> JSONResponse:
    """Service health check endpoint with detailed status.

    Returns 200 when all dependencies (Redis, SQLite, disk) are reachable and
    within thresholds; 503 otherwise so that container orchestrators can
    recycle the process rather than sending it live traffic.
    """
    settings = get_settings()
    pool = get_worker_pool()

    uptime = _health.uptime
    timeout = settings.health_probe_timeout_seconds
    sqlite_names = ("jobs.db", "errors.db", "results_meta.db")
    project_summary_task = asyncio.create_task(
        _project_summary_readiness_probe(
            enabled=settings.health_include_projects,
            timeout=timeout,
        )
    )
    redis_task = asyncio.create_task(
        _timed_async_probe("redis", probe_redis(pool), timeout)
    )
    queue_depth_task = asyncio.create_task(_queue_depth_readiness_probe(pool, timeout))
    sqlite_tasks = [
        asyncio.create_task(_timed_async_probe(name, probe_sqlite(name), timeout))
        for name in sqlite_names
    ]
    _ensure_readiness_probe_executor()
    artifact_task = asyncio.create_task(
        _timed_sync_probe(
            "result storage",
            lambda: probe_result_storage(settings.storage_results_dir),
            timeout,
            _result_storage_probe,
        )
    )
    disk_task = asyncio.create_task(
        _timed_sync_probe(
            "disk",
            lambda: probe_disk(
                settings.storage_results_dir,
                settings.health_disk_free_min_mb,
            ),
            timeout,
            _disk_probe,
        )
    )
    await asyncio.gather(
        project_summary_task,
        redis_task,
        queue_depth_task,
        *sqlite_tasks,
        artifact_task,
        disk_task,
    )

    projects, project_summary_probe = project_summary_task.result()
    redis_probe = redis_task.result()
    queue_depths, queue_depth_probe = queue_depth_task.result()
    if not queue_depth_probe.ok:
        redis_probe = queue_depth_probe
    sqlite_results = [task.result() for task in sqlite_tasks]
    sqlite_probe = ProbeResult(
        all(result.ok for result in sqlite_results),
        next((result.detail for result in sqlite_results if not result.ok), None),
    )
    artifact_probe = artifact_task.result()
    disk_probe = disk_task.result()
    if allowed_projects is not None:
        projects = {
            project: summary
            for project, summary in projects.items()
            if project in allowed_projects
        }
    background_probes = _background_probes()

    dependencies = {
        "redis": {"ok": redis_probe.ok, "detail": redis_probe.detail},
        "sqlite": {"ok": sqlite_probe.ok, "detail": sqlite_probe.detail},
        "sqlite_jobs": {"ok": sqlite_results[0].ok, "detail": sqlite_results[0].detail},
        "sqlite_errors": {"ok": sqlite_results[1].ok, "detail": sqlite_results[1].detail},
        "sqlite_results": {"ok": sqlite_results[2].ok, "detail": sqlite_results[2].detail},
        "result_storage": {"ok": artifact_probe.ok, "detail": artifact_probe.detail},
        "disk": {"ok": disk_probe.ok, "detail": disk_probe.detail},
        "project_summary": {
            "ok": project_summary_probe.ok,
            "detail": project_summary_probe.detail,
        },
    }

    all_ok = (
        redis_probe.ok
        and sqlite_probe.ok
        and artifact_probe.ok
        and disk_probe.ok
        and project_summary_probe.ok
        and all(probe.ok for probe in background_probes.values())
    )
    if not all_ok:
        status = "unhealthy"
    elif pool.active_tasks >= pool.max_concurrent:
        status = "degraded"
    else:
        status = "ok"

    body = {
        "status": status,
        "uptime_seconds": round(uptime, 1),
        "workers": {
            "max_concurrent": pool.max_concurrent,
            "active_tasks": pool.active_tasks,
            "max_browsers": pool.max_browsers,
            "active_browsers": pool.active_browsers,
            "queue_depths": queue_depths,
        },
        "dependencies": dependencies,
        "background_tasks": {
            name: {"ok": probe.ok, "detail": probe.detail}
            for name, probe in background_probes.items()
        },
        "projects": projects,
    }
    return JSONResponse(status_code=200 if all_ok else 503, content=body)


@app.get("/health", response_model=LivenessResponse)
@app.get("/health/live", response_model=LivenessResponse)
async def liveness() -> dict[str, str]:
    """Cheap public process liveness with no deployment diagnostics."""

    return {"status": "ok"}


@app.get(
    "/health/ready",
    response_model=HealthResponse,
    responses={
        401: {"model": ErrorEnvelope},
        403: {"model": ErrorEnvelope},
        503: {"model": HealthResponse},
        500: {"model": ErrorEnvelope},
    },
)
async def readiness(request: Request) -> JSONResponse:
    """Detailed dependency/capacity diagnostics for monitoring credentials."""

    caller = authorize_request(request, AuthScope.health_detail)
    return await health(allowed_projects=caller.projects)


async def _refresh_metrics() -> None:
    global _metrics_refreshed_at
    settings = get_settings()
    now = time.monotonic()
    if now - _metrics_refreshed_at < settings.metrics_refresh_interval_seconds:
        return
    async with _metrics_refresh_lock:
        now = time.monotonic()
        if now - _metrics_refreshed_at < settings.metrics_refresh_interval_seconds:
            return
        started = time.perf_counter()
        pool = get_worker_pool()
        timeout = settings.health_probe_timeout_seconds
        outbox = getattr(app.state, "webhook_outbox_store", None)
        ACTIVE_WORK.labels("jobs").set(pool.active_tasks)
        ACTIVE_WORK.labels("browsers").set(pool.active_browsers)
        WORK_CAPACITY.labels("jobs").set(pool.max_concurrent)
        WORK_CAPACITY.labels("browsers").set(pool.max_browsers)
        _ensure_readiness_probe_executor()

        async def _probe_queue() -> None:
            try:
                queue_snapshot = await asyncio.wait_for(
                    pool.queue_operational_snapshot(), timeout=timeout
                )
            except Exception:
                METRICS_REFRESH_FAILURES.labels("queue").inc()
            else:
                for priority, (depth, age_seconds) in queue_snapshot.items():
                    QUEUE_DEPTH.labels(priority).set(depth)
                    QUEUE_OLDEST_AGE.labels(priority).set(age_seconds)

        async def _probe_webhook() -> None:
            if outbox is None:
                METRICS_REFRESH_FAILURES.labels("webhook").inc()
                return
            try:
                summary = await asyncio.wait_for(outbox.summarize(), timeout=timeout)
            except Exception:
                METRICS_REFRESH_FAILURES.labels("webhook").inc()
            else:
                WEBHOOK_BACKLOG.labels("pending").set(summary.pending)
                WEBHOOK_BACKLOG.labels("delivered").set(summary.delivered)
                WEBHOOK_BACKLOG.labels("failed").set(summary.failed)
                WEBHOOK_OLDEST_AGE.set(summary.oldest_pending_age_seconds or 0.0)

        async def _probe_cleanup_backlog() -> None:
            if outbox is None or not callable(
                getattr(outbox, "summarize_cleanup_backlog", None)
            ):
                return
            observed_at = utc_now()
            tombstone_before = observed_at - timedelta(
                days=settings.history_webhook_tombstone_retention_days
            )
            try:
                backlog_groups = await asyncio.wait_for(
                    asyncio.gather(
                        get_result_store().summarize_cleanup_backlog(
                            expired_before=(
                                observed_at
                                - timedelta(days=settings.storage_retention_days)
                            ),
                            max_results_per_job=(
                                settings.storage_max_results_per_job
                            ),
                        ),
                        get_job_store().summarize_cleanup_backlog(
                            observed_at=observed_at,
                            adhoc_expired_before=(
                                observed_at
                                - timedelta(
                                    days=settings.history_adhoc_job_retention_days
                                )
                            ),
                            scheduled_expired_before=(
                                observed_at
                                - timedelta(
                                    days=settings.history_scheduled_run_retention_days
                                )
                            ),
                            tombstone_expired_before=tombstone_before,
                            max_scheduled_runs_per_job=(
                                settings.history_scheduled_run_retention_count
                            ),
                        ),
                        get_error_store().summarize_cleanup_backlog(
                            expired_before=(
                                observed_at
                                - timedelta(days=settings.history_error_retention_days)
                            ),
                        ),
                        outbox.summarize_cleanup_backlog(
                            delivered_before=(
                                observed_at
                                - timedelta(
                                    days=settings.webhook_delivered_retention_days
                                )
                            ),
                            failed_before=(
                                observed_at
                                - timedelta(
                                    days=settings.webhook_failed_retention_days
                                )
                            ),
                        ),
                    ),
                    timeout=timeout,
                )
            except Exception:
                METRICS_REFRESH_FAILURES.labels("cleanup_backlog").inc()
            else:
                snapshots = {
                    category: snapshot
                    for group in backlog_groups
                    for category, snapshot in group.items()
                }
                set_cleanup_backlog(snapshots, observed_at=observed_at)

        async def _probe_disk() -> None:
            probe = asyncio.wrap_future(
                _metrics_disk_probe.submit(
                    lambda: shutil.disk_usage(settings.storage_results_dir)
                )
            )
            consume_result_when_done(probe)
            try:
                disk_usage = await asyncio.wait_for(shield(probe), timeout=timeout)
            except Exception:
                METRICS_REFRESH_FAILURES.labels("result_storage").inc()
            else:
                DISK_FREE_BYTES.set(disk_usage.free)

        # The worker samples memory only when it could start work, so a full
        # worker would otherwise leave the headroom gauge stale.
        async def _probe_memory() -> None:
            probe = asyncio.wrap_future(
                _metrics_memory_probe.submit(
                    lambda: memory_headroom_mb(settings.workers_memory_limit_mb)
                )
            )
            consume_result_when_done(probe)
            try:
                await asyncio.wait_for(shield(probe), timeout=timeout)
            except Exception:
                METRICS_REFRESH_FAILURES.labels("memory").inc()

        await asyncio.gather(
            _probe_queue(),
            _probe_webhook(),
            _probe_cleanup_backlog(),
            _probe_disk(),
            _probe_memory(),
        )
        for name, probe in _background_probes().items():
            BACKGROUND_TASK.labels(name).set(1 if probe.ok else 0)
        _metrics_refreshed_at = time.monotonic()
        METRICS_REFRESH_DURATION.observe(time.perf_counter() - started)


@app.get(
    "/metrics",
    response_class=Response,
    responses=ERROR_RESPONSES,
)
async def metrics(request: Request) -> Response:
    """Authenticated Prometheus text exposition with cached durable gauges."""

    authorize_request(request, AuthScope.health_detail)
    await _refresh_metrics()
    return Response(
        render_metrics(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
