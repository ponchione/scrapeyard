"""Unit tests for webhook/dispatcher.py — retry, backoff, and lifecycle."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Collection
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, cast
from unittest.mock import AsyncMock
from urllib.parse import urlparse, urlunparse

import httpx
import pytest

from scrapeyard.common.dt import as_utc
from scrapeyard.config.schema import WebhookConfig
from scrapeyard.engine.url_guard import (
    ResolvedPublicURL,
    URLResolutionError,
    resolve_public_url,
)
from scrapeyard.storage.webhook_outbox import (
    WebhookDelivery,
    WebhookDeliveryCreate,
    WebhookDeliveryHeader,
    WebhookDeliveryStatus,
    WebhookFailureReason,
    WebhookOutboxSummary,
)
from scrapeyard.webhook import http_delivery
from scrapeyard.webhook.dispatcher import (
    HttpWebhookDispatcher,
    WebhookDispatchResult,
    WebhookDispatchStatus,
    WebhookRequestConfig,
)

FIXED_NOW = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _pin_test_webhook_hosts(monkeypatch) -> None:
    """Keep fake .example hosts deterministic while retaining literal-IP guards."""

    def _resolve(url: str) -> ResolvedPublicURL:
        parsed = urlparse(url)
        if (
            parsed.hostname
            and parsed.hostname.endswith(".example.com")
            or parsed.hostname == "example.com"
        ):
            port = f":{parsed.port}" if parsed.port is not None else ""
            return ResolvedPublicURL(
                urlunparse(parsed._replace(netloc=f"93.184.216.34{port}")),
                f"{parsed.hostname}{port}",
                parsed.hostname,
            )
        return resolve_public_url(url)

    monkeypatch.setattr("scrapeyard.webhook.dispatcher.resolve_public_url", _resolve)


def _webhook_config(url: str = "https://example.com/hook") -> WebhookConfig:
    return WebhookConfig(url=cast(Any, url), headers={}, timeout=5)


def _response(status_code: int = 200, *, headers: dict[str, Any] | None = None) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        headers=headers,
        request=httpx.Request("POST", "https://example.com"),
    )


def _payload(delivery_id: str = "delivery-1") -> dict[str, Any]:
    return {
        "delivery_id": delivery_id,
        "event": "job.complete",
        "job_id": "job-1",
        "run_id": "run-1",
    }


class _EndlessResponseStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.bytes_read = 0
        self.closed = False

    async def __aiter__(self):
        while True:
            self.bytes_read += 16 * 1024
            yield b"x" * (16 * 1024)

    async def aclose(self) -> None:
        self.closed = True


def _route_hooks_to(monkeypatch, connect_base: str) -> None:
    """Send hooks.example.com webhooks to a loopback test server."""

    def _resolve(url: str) -> ResolvedPublicURL:
        parsed = urlparse(url)
        assert parsed.hostname == "hooks.example.com"
        return ResolvedPublicURL(
            f"{connect_base}{parsed.path}",
            "hooks.example.com",
            "hooks.example.com",
        )

    monkeypatch.setattr("scrapeyard.webhook.dispatcher.resolve_public_url", _resolve)


async def _loopback_server(handler) -> tuple[asyncio.AbstractServer, str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}"


async def _read_webhook_request(reader: asyncio.StreamReader) -> None:
    head = await reader.readuntil(b"\r\n\r\n")
    match = re.search(rb"content-length: *(\d+)", head, re.IGNORECASE)
    await reader.readexactly(int(match.group(1)) if match else 0)


def _trickling_webhook_handler(prefix: bytes, unit: bytes):
    """Answer with *prefix*, then send *unit* every 50 ms so no read ever stalls."""

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_webhook_request(reader)
            writer.write(prefix)
            await writer.drain()
            for _ in range(200):
                writer.write(unit)
                await writer.drain()
                await asyncio.sleep(0.015)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    return handler


class MemoryWebhookOutboxStore:
    def __init__(self) -> None:
        self.deliveries: dict[str, WebhookDelivery] = {}

    async def seed_delivery(
        self,
        delivery: WebhookDeliveryCreate,
        *,
        now: datetime | None = None,
    ) -> None:
        if delivery.delivery_id in self.deliveries:
            return
        created_at = now or datetime.now(timezone.utc)
        self.deliveries[delivery.delivery_id] = WebhookDelivery(
            delivery_id=delivery.delivery_id,
            job_id=delivery.job_id,
            run_id=delivery.run_id,
            event=delivery.event,
            url=delivery.url,
            headers=delivery.headers,
            timeout_seconds=delivery.timeout_seconds,
            payload=delivery.payload,
            status=WebhookDeliveryStatus.pending,
            attempts=0,
            next_attempt_at=delivery.next_attempt_at,
            last_attempt_at=None,
            delivered_at=None,
            failed_at=None,
            failure_reason=None,
            last_error=None,
            scrubbed_at=None,
            created_at=created_at,
            updated_at=created_at,
        )

    def _pending(self, exclude_ids: Collection[str] = ()) -> list[WebhookDelivery]:
        excluded = set(exclude_ids)
        return [
            d
            for d in self.deliveries.values()
            if d.status is WebhookDeliveryStatus.pending and d.delivery_id not in excluded
        ]

    @staticmethod
    def _header(d: WebhookDelivery) -> WebhookDeliveryHeader:
        return WebhookDeliveryHeader(
            d.delivery_id, d.job_id, d.run_id, d.event, d.attempts, d.next_attempt_at, d.created_at
        )

    async def list_due_pending_headers(
        self,
        *,
        now: datetime,
        limit: int,
        exclude_ids: Collection[str] = (),
    ) -> list[WebhookDeliveryHeader]:
        rows = sorted(
            (d for d in self._pending(exclude_ids) if d.next_attempt_at <= now),
            key=lambda d: (d.next_attempt_at, d.created_at, d.delivery_id),
        )
        return [self._header(d) for d in rows[:limit]]

    async def list_exhausted_pending_headers(
        self,
        *,
        attempts_gte: int,
        created_at_lte: datetime,
        limit: int,
        exclude_ids: Collection[str] = (),
    ) -> list[WebhookDeliveryHeader]:
        rows = sorted(
            (
                d
                for d in self._pending(exclude_ids)
                if d.attempts >= attempts_gte or d.created_at <= created_at_lte
            ),
            key=lambda d: (d.created_at, d.delivery_id),
        )
        return [self._header(d) for d in rows[:limit]]

    async def next_pending_wakeup(
        self,
        *,
        exclude_ids: Collection[str] = (),
    ) -> tuple[datetime | None, datetime | None]:
        pending = self._pending(exclude_ids)
        if not pending:
            return None, None
        return min(d.next_attempt_at for d in pending), min(d.created_at for d in pending)

    async def summarize(self, *, now: datetime | None = None) -> WebhookOutboxSummary:
        observed_at = now or datetime.now(timezone.utc)
        pending = self._pending()
        attempts = [d.attempts for d in pending]
        _, oldest = await self.next_pending_wakeup()
        return WebhookOutboxSummary(
            pending=len(pending),
            delivered=sum(d.status is WebhookDeliveryStatus.delivered for d in self.deliveries.values()),
            failed=sum(d.status is WebhookDeliveryStatus.failed for d in self.deliveries.values()),
            oldest_pending_age_seconds=(
                None if oldest is None else max(0.0, (observed_at - oldest).total_seconds())
            ),
            pending_attempts_min=min(attempts) if attempts else None,
            pending_attempts_max=max(attempts) if attempts else None,
            pending_attempts_total=sum(attempts),
        )

    def _update_pending(
        self,
        delivery_id: str,
        *,
        expected_attempts: int | None,
        attempts: int,
        timestamp: datetime,
        **changes: Any,
    ) -> bool:
        delivery = self.deliveries[delivery_id]
        if delivery.status is not WebhookDeliveryStatus.pending:
            return False
        if expected_attempts is not None and delivery.attempts != expected_attempts:
            return False
        delta = attempts if expected_attempts is None else 0
        self.deliveries[delivery_id] = replace(
            delivery,
            attempts=delivery.attempts + delta,
            last_attempt_at=timestamp if (expected_attempts is None and delta) else delivery.last_attempt_at,
            updated_at=timestamp,
            **changes,
        )
        return True

    async def begin_attempt(
        self,
        delivery_id: str,
        *,
        expected_attempts: int,
        attempted_at: datetime,
    ) -> WebhookDelivery | None:
        delivery = self.deliveries[delivery_id]
        if delivery.status is not WebhookDeliveryStatus.pending or delivery.attempts != expected_attempts:
            return None
        reserved = replace(
            delivery, attempts=delivery.attempts + 1, last_attempt_at=attempted_at, updated_at=attempted_at
        )
        self.deliveries[delivery_id] = reserved
        return reserved

    async def mark_delivered(
        self,
        delivery_id: str,
        *,
        delivered_at: datetime,
        expected_attempts: int | None = None,
        attempts: int = 1,
    ) -> bool:
        return self._update_pending(
            delivery_id,
            expected_attempts=expected_attempts,
            attempts=attempts,
            timestamp=delivered_at,
            status=WebhookDeliveryStatus.delivered,
            delivered_at=delivered_at,
            last_error=None,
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
        return self._update_pending(
            delivery_id,
            expected_attempts=expected_attempts,
            attempts=attempts,
            timestamp=attempted_at,
            status=WebhookDeliveryStatus.pending,
            next_attempt_at=next_attempt_at,
            last_error=last_error,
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
        return self._update_pending(
            delivery_id,
            expected_attempts=expected_attempts,
            attempts=attempts,
            timestamp=failed_at,
            status=WebhookDeliveryStatus.failed,
            failed_at=failed_at,
            failure_reason=reason,
            last_error=last_error,
        )


def _mock_client(*, return_value: Any = None, side_effect: Any = None) -> AsyncMock:
    client = AsyncMock()
    if side_effect is not None:
        client.send = AsyncMock(side_effect=side_effect)
    else:
        client.send = AsyncMock(return_value=_response() if return_value is None else return_value)
    return client


@asynccontextmanager
async def _loopback_dispatcher(monkeypatch, handler):
    server, connect_base = await _loopback_server(handler)
    _route_hooks_to(monkeypatch, connect_base)
    dispatcher = HttpWebhookDispatcher()
    try:
        yield dispatcher
    finally:
        await dispatcher.shutdown(timeout=1)
        server.close()
        await server.wait_closed()


async def _wait_ignoring_cancellation(started: asyncio.Event, release: asyncio.Event) -> None:
    started.set()
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue


async def _wait_until(condition) -> None:
    for _ in range(50):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestSendOnce:
    async def test_default_client_ignores_ambient_proxy_configuration(self, monkeypatch) -> None:
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(var, "http://127.0.0.1:9999")
        dispatcher = HttpWebhookDispatcher()

        client = await dispatcher._client_pool.acquire("example.com")
        try:
            assert client.trust_env is False
        finally:
            await dispatcher._client_pool.release("example.com", client)
            await dispatcher.shutdown(timeout=1)

    async def test_send_once_blocks_non_public_persisted_urls(self) -> None:
        client = _mock_client()
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: client)

        result = await dispatcher.send_once(
            WebhookRequestConfig(url="http://127.0.0.1/hook", headers={}, timeout=5), {}
        )

        assert result.status is WebhookDispatchStatus.permanent_failed
        assert "unsafe" in (result.last_error or "")
        client.send.assert_not_awaited()

    async def test_send_once_disables_http_redirect_following(self) -> None:
        client = _mock_client()
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: client)

        result = await dispatcher.send_once(_webhook_config(), {})

        assert result.status is WebhookDispatchStatus.delivered
        assert client.send.await_args.kwargs["follow_redirects"] is False
        assert client.send.await_args.kwargs["stream"] is True
        request = client.send.await_args.args[0]
        assert str(request.url) == "https://93.184.216.34/hook"
        assert request.headers["Host"] == "example.com"
        assert request.extensions["sni_hostname"] == "example.com"

    async def test_send_once_reads_at_most_a_small_response_body(self) -> None:
        stream = _EndlessResponseStream()
        response = httpx.Response(
            503,
            headers={"Retry-After": "2"},
            stream=stream,
            request=httpx.Request("POST", "https://example.com/hook"),
        )
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: _mock_client(return_value=response))

        result = await dispatcher.send_once(_webhook_config(), {})

        assert result.status is WebhookDispatchStatus.retryable_failed
        assert result.retry_after_seconds == 2
        assert 0 < stream.bytes_read <= 80 * 1024
        assert stream.closed is True

    async def test_send_once_reuses_connections_to_the_same_receiver(self, monkeypatch) -> None:
        connections = 0

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal connections
            connections += 1
            try:
                while True:
                    await _read_webhook_request(reader)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            finally:
                writer.close()
                with suppress(BrokenPipeError, ConnectionResetError):
                    await writer.wait_closed()

        config = WebhookRequestConfig(url="http://hooks.example.com/hook", headers={}, timeout=5)
        async with _loopback_dispatcher(monkeypatch, handler) as dispatcher:
            results = [await dispatcher.send_once(config, _payload()) for _ in range(5)]

        assert {result.status for result in results} == {WebhookDispatchStatus.delivered}
        assert connections == 1

    async def test_send_once_times_out_a_trickling_receiver_at_the_total_timeout(
        self, monkeypatch
    ) -> None:
        config = WebhookRequestConfig(url="http://hooks.example.com/hook", headers={}, timeout=0.08)
        started = time.monotonic()
        async with _loopback_dispatcher(
            monkeypatch, _trickling_webhook_handler(b"HTTP/1.1 200 OK\r\nX-Trickle: ", b"a")
        ) as dispatcher:
            result = await asyncio.wait_for(dispatcher.send_once(config, _payload()), timeout=5)
            elapsed = time.monotonic() - started

        assert result.status is WebhookDispatchStatus.retryable_failed
        assert result.reason_code is not None
        assert result.reason_code.value == "transport_failure"
        assert 0.07 <= elapsed < 2

    async def test_send_once_keeps_the_status_when_the_body_trickles_past_the_deadline(
        self, monkeypatch
    ) -> None:
        config = WebhookRequestConfig(url="http://hooks.example.com/hook", headers={}, timeout=0.08)
        started = time.monotonic()
        async with _loopback_dispatcher(
            monkeypatch,
            _trickling_webhook_handler(
                b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 7\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n",
                b"1\r\nx\r\n",
            ),
        ) as dispatcher:
            result = await asyncio.wait_for(dispatcher.send_once(config, _payload()), timeout=5)
            elapsed = time.monotonic() - started

        assert result.status is WebhookDispatchStatus.retryable_failed
        assert result.last_error == "HTTP 503"
        assert result.retry_after_seconds == 7
        assert elapsed < 2

    async def test_send_once_isolates_clients_by_logical_tls_hostname(self) -> None:
        first_client = _mock_client()
        second_client = _mock_client(side_effect=httpx.ConnectError("certificate mismatch"))
        clients = iter((first_client, second_client))
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: next(clients))

        first = await dispatcher.send_once(_webhook_config("https://first.example.com/hook"), {})
        second = await dispatcher.send_once(_webhook_config("https://second.example.com/hook"), {})

        assert first.status is WebhookDispatchStatus.delivered
        assert second.status is WebhookDispatchStatus.retryable_failed
        first_client.send.assert_awaited_once()
        second_client.send.assert_awaited_once()
        assert set(dispatcher._client_pool._clients) == {"first.example.com", "second.example.com"}

    async def test_hostname_client_cache_is_bounded_and_closes_lru_entries(self) -> None:
        clients: list[AsyncMock] = []

        def make_client() -> AsyncMock:
            client = _mock_client()
            clients.append(client)
            return client

        dispatcher = HttpWebhookDispatcher(
            client_factory=make_client, client_cache_max_size=3, client_cache_idle_ttl_seconds=60
        )

        for index in range(12):
            result = await dispatcher.send_once(
                _webhook_config(f"https://host-{index}.example.com/hook"), {}
            )
            assert result.status is WebhookDispatchStatus.delivered
            assert len(dispatcher._client_pool._clients) <= 3

        assert len(clients) == 12
        assert all(client.aclose.await_count == 1 for client in clients[:-3])
        assert all(client.aclose.await_count == 0 for client in clients[-3:])
        await dispatcher.shutdown()
        assert all(client.aclose.await_count == 1 for client in clients)

    async def test_capacity_wait_does_not_evict_an_in_flight_client(self) -> None:
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        clients: list[AsyncMock] = []

        async def hold_request(*_args, **_kwargs):
            first_started.set()
            await release_first.wait()
            return _response()

        def make_client() -> AsyncMock:
            client = _mock_client(side_effect=hold_request) if not clients else _mock_client()
            clients.append(client)
            return client

        dispatcher = HttpWebhookDispatcher(
            client_factory=make_client, client_cache_max_size=1, client_cache_idle_ttl_seconds=60
        )
        first = asyncio.create_task(
            dispatcher.send_once(_webhook_config("https://first.example.com/hook"), {})
        )
        await asyncio.wait_for(first_started.wait(), timeout=1)
        second = asyncio.create_task(
            dispatcher.send_once(_webhook_config("https://second.example.com/hook"), {})
        )
        await asyncio.sleep(0)

        assert len(clients) == 1
        assert clients[0].aclose.await_count == 0
        assert not second.done()

        release_first.set()
        first_result, second_result = await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        assert first_result.status is WebhookDispatchStatus.delivered
        assert second_result.status is WebhookDispatchStatus.delivered
        assert clients[0].aclose.await_count == 1
        await dispatcher.shutdown()

    async def test_idle_hostname_client_expires_and_closes_promptly(self) -> None:
        client = _mock_client()
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client,
            client_cache_max_size=2,
            client_cache_idle_ttl_seconds=0.01,
        )

        await dispatcher.send_once(_webhook_config(), {})
        await _wait_until(lambda: len(dispatcher._client_pool._clients) == 0)

        client.aclose.assert_awaited_once_with()

    async def test_send_once_treats_dns_availability_failure_as_retryable(self, monkeypatch) -> None:
        def _temporary_resolution_failure(_url: str) -> ResolvedPublicURL:
            raise URLResolutionError("temporary resolver failure")

        monkeypatch.setattr(
            "scrapeyard.webhook.dispatcher.resolve_public_url", _temporary_resolution_failure
        )
        client_factory = AsyncMock()
        dispatcher = HttpWebhookDispatcher(client_factory=client_factory)

        result = await dispatcher.send_once(_webhook_config(), {})

        assert result.status is WebhookDispatchStatus.retryable_failed
        assert result.reason_code is not None
        assert result.reason_code.value == "transport_failure"
        client_factory.assert_not_called()


class TestBackoffDelay:
    def test_exponential_backoff(self) -> None:
        policy = HttpWebhookDispatcher(backoff_base=1.0, backoff_max=30.0)._retry_policy
        assert [policy.backoff_delay(i) for i in range(4)] == [1.0, 2.0, 4.0, 8.0]

    def test_backoff_cap(self) -> None:
        policy = HttpWebhookDispatcher(backoff_base=1.0, backoff_max=5.0)._retry_policy
        assert policy.backoff_delay(0) == 1.0
        assert policy.backoff_delay(10) == 5.0  # capped
        # A power of two this large no longer converts to a float.
        assert policy.backoff_delay(1024) == 5.0

    @pytest.mark.parametrize(
        ("status", "retryable"),
        [(500, True), (502, True), (503, True), (429, True), (400, False), (404, False), (200, False)],
    )
    def test_is_retryable_status(self, status: int, retryable: bool) -> None:
        assert http_delivery.is_retryable_status(status) is retryable


class TestDurableOutboxDispatch:
    async def test_submit_persists_delivery_before_http_attempt_finishes(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        release_post = asyncio.Event()

        async def _post(*_args, **_kwargs):
            await release_post.wait()
            return _response(200)

        client = AsyncMock()
        client.send = AsyncMock(side_effect=_post)
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: client, outbox_store=outbox)

        await _enqueue_memory_delivery(outbox, delivery_id="delivery-1", created_at=datetime.now(timezone.utc))
        await dispatcher.startup()

        persisted = outbox.deliveries["delivery-1"]
        assert persisted.status is WebhookDeliveryStatus.pending
        assert persisted.payload["delivery_id"] == "delivery-1"
        release_post.set()
        await _wait_until(lambda: outbox.deliveries["delivery-1"].status is WebhookDeliveryStatus.delivered)
        await dispatcher.shutdown(timeout=1.0)
        assert outbox.deliveries["delivery-1"].status is WebhookDeliveryStatus.delivered

    async def test_retryable_failure_leaves_delivery_pending_with_next_attempt(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        client = AsyncMock()
        client.send = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client, backoff_base=60.0, outbox_store=outbox
        )

        await _enqueue_memory_delivery(outbox, delivery_id="delivery-1", created_at=datetime.now(timezone.utc))
        await dispatcher.startup()
        await _wait_until(lambda: outbox.deliveries["delivery-1"].last_error is not None)

        delivery = outbox.deliveries["delivery-1"]
        assert delivery.status is WebhookDeliveryStatus.pending
        assert delivery.last_error == "Transport failure: TimeoutException"
        assert delivery.last_attempt_at is not None
        assert delivery.next_attempt_at > delivery.last_attempt_at
        await dispatcher.shutdown(timeout=0.01)

    async def test_temporary_dns_failure_keeps_durable_delivery_pending(self, monkeypatch) -> None:
        def _temporary_resolution_failure(_url: str) -> ResolvedPublicURL:
            raise URLResolutionError("EAI_AGAIN")

        monkeypatch.setattr("scrapeyard.webhook.dispatcher.resolve_public_url", _temporary_resolution_failure)
        persisted, _ = await _process_one(delivery_id="dns-retry", backoff_base=60.0)

        assert persisted.status is WebhookDeliveryStatus.pending
        assert persisted.attempts == 1
        assert persisted.last_error == "Transport failure: URLResolutionError"
        assert persisted.last_attempt_at is not None
        assert persisted.next_attempt_at > persisted.last_attempt_at

    async def test_nonretryable_4xx_marks_delivery_permanently_failed(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        client = AsyncMock()
        client.send = AsyncMock(return_value=_response(404))
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: client, outbox_store=outbox)

        await _enqueue_memory_delivery(outbox, delivery_id="delivery-1", created_at=datetime.now(timezone.utc))
        await dispatcher.startup()
        await _wait_until(lambda: outbox.deliveries["delivery-1"].status is WebhookDeliveryStatus.failed)
        await dispatcher.shutdown(timeout=1.0)

        delivery = outbox.deliveries["delivery-1"]
        assert delivery.status is WebhookDeliveryStatus.failed
        assert delivery.attempts == 1
        assert delivery.last_error == "HTTP 404"
        assert delivery.failure_reason is WebhookFailureReason.permanent_http_response

    async def test_startup_marks_unsafe_persisted_delivery_failed_without_http(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        now = datetime.now(timezone.utc)
        await _enqueue_memory_delivery(
            outbox,
            delivery_id="delivery-1",
            created_at=now,
            next_attempt_at=now - timedelta(seconds=1),
            url="http://127.0.0.1/hook",
        )
        client = AsyncMock()
        client.send = AsyncMock(return_value=_response(200))
        dispatcher = HttpWebhookDispatcher(client_factory=lambda: client, outbox_store=outbox)

        await dispatcher.startup()
        await _wait_until(lambda: outbox.deliveries["delivery-1"].status is WebhookDeliveryStatus.failed)
        await dispatcher.shutdown(timeout=1.0)

        client.send.assert_not_awaited()
        delivery = outbox.deliveries["delivery-1"]
        assert delivery.status is WebhookDeliveryStatus.failed
        assert "non-public" in (delivery.last_error or "")
        assert delivery.failure_reason is WebhookFailureReason.unsafe_url

    def test_as_utc_treats_naive_persisted_time_as_utc(self) -> None:
        assert as_utc(datetime(2026, 4, 24, 12, 1)) == datetime(
            2026, 4, 24, 12, 1, tzinfo=timezone.utc
        )


async def _enqueue_memory_delivery(
    outbox: MemoryWebhookOutboxStore,
    *,
    delivery_id: str,
    created_at: datetime,
    next_attempt_at: datetime | None = None,
    url: str = "https://hooks.example.com/scrapeyard",
) -> WebhookDelivery:
    await outbox.seed_delivery(
        WebhookDeliveryCreate(
            delivery_id=delivery_id,
            job_id=f"job-{delivery_id}",
            run_id=f"run-{delivery_id}",
            event="job.complete",
            url=url,
            headers={"Authorization": "secret"},
            timeout_seconds=5.0,
            payload=_payload(delivery_id)
            | {"job_id": f"job-{delivery_id}", "run_id": f"run-{delivery_id}"},
            next_attempt_at=next_attempt_at or created_at,
        ),
        now=created_at,
    )
    return outbox.deliveries[delivery_id]


async def _process_one(
    *,
    delivery_id: str = "delivery-1",
    response: httpx.Response | Exception | None = None,
    created_at: datetime | None = None,
    next_attempt_at: datetime | None = None,
    attempts: int = 0,
    now: datetime | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    **dispatcher_kwargs: Any,
) -> tuple[WebhookDelivery, AsyncMock]:
    outbox = MemoryWebhookOutboxStore()
    delivery = await _enqueue_memory_delivery(
        outbox,
        delivery_id=delivery_id,
        created_at=created_at or datetime.now(timezone.utc),
        next_attempt_at=next_attempt_at,
    )
    if attempts:
        delivery = replace(delivery, attempts=attempts)
        outbox.deliveries[delivery_id] = delivery
    client = AsyncMock()
    if isinstance(response, Exception):
        client.send.side_effect = response
    elif response is not None:
        client.send.return_value = response
    dispatcher = HttpWebhookDispatcher(
        client_factory=lambda: client, outbox_store=outbox, **dispatcher_kwargs
    )
    if monkeypatch is not None and now is not None:
        monkeypatch.setattr("scrapeyard.webhook.dispatcher.utc_now", lambda: now)
    await dispatcher._process_delivery(delivery)
    return outbox.deliveries[delivery_id], client


class TestPersistentRetryBounds:
    async def test_max_attempts_one_performs_one_total_http_attempt(self) -> None:
        persisted, client = await _process_one(
            delivery_id="one-attempt", response=_response(503), max_delivery_attempts=1
        )
        client.send.assert_awaited_once()
        assert persisted.attempts == 1
        assert persisted.status is WebhookDeliveryStatus.failed
        assert persisted.failure_reason is WebhookFailureReason.attempt_exhausted

    async def test_row_already_at_attempt_limit_fails_without_http(self) -> None:
        persisted, client = await _process_one(
            delivery_id="already-exhausted", attempts=3, max_delivery_attempts=3
        )
        client.send.assert_not_awaited()
        assert persisted.status is WebhookDeliveryStatus.failed
        assert persisted.attempts == 3
        assert persisted.failure_reason is WebhookFailureReason.attempt_exhausted

    async def test_attempt_count_survives_restart_and_delivery_id_is_reused(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        delivery = await _enqueue_memory_delivery(
            outbox, delivery_id="restart", created_at=datetime.now(timezone.utc)
        )
        failing_client = AsyncMock()
        failing_client.send.side_effect = httpx.TimeoutException("secret endpoint detail")
        await HttpWebhookDispatcher(
            client_factory=lambda: failing_client,
            outbox_store=outbox,
            max_delivery_attempts=3,
            backoff_base=1,
        )._process_delivery(delivery)
        after_failure = outbox.deliveries["restart"]
        assert after_failure.attempts == 1
        assert after_failure.status is WebhookDeliveryStatus.pending

        success_client = AsyncMock()
        success_client.send.return_value = _response()
        await HttpWebhookDispatcher(
            client_factory=lambda: success_client,
            outbox_store=outbox,
            max_delivery_attempts=3,
        )._process_delivery(after_failure)

        persisted = outbox.deliveries["restart"]
        assert persisted.status is WebhookDeliveryStatus.delivered
        assert persisted.attempts == 2
        assert persisted.delivery_id == "restart"

    async def test_age_just_below_boundary_may_attempt_and_boundary_does_not(
        self, monkeypatch
    ) -> None:
        outbox = MemoryWebhookOutboxStore()
        below = await _enqueue_memory_delivery(outbox, delivery_id="below-age", created_at=FIXED_NOW)
        at_boundary = await _enqueue_memory_delivery(outbox, delivery_id="at-age", created_at=FIXED_NOW)
        client = AsyncMock()
        client.send.return_value = _response()
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client, outbox_store=outbox, max_delivery_age_seconds=10
        )

        monkeypatch.setattr(
            "scrapeyard.webhook.dispatcher.utc_now",
            lambda: FIXED_NOW + timedelta(seconds=9, microseconds=999999),
        )
        await dispatcher._process_delivery(below)
        monkeypatch.setattr(
            "scrapeyard.webhook.dispatcher.utc_now",
            lambda: FIXED_NOW + timedelta(seconds=10),
        )
        await dispatcher._process_delivery(at_boundary)

        assert client.send.await_count == 1
        assert outbox.deliveries["below-age"].status is WebhookDeliveryStatus.delivered
        assert outbox.deliveries["at-age"].failure_reason is WebhookFailureReason.age_exhausted

    async def test_row_that_ages_out_before_future_due_time_does_not_send(
        self, monkeypatch
    ) -> None:
        persisted, client = await _process_one(
            delivery_id="aged-while-waiting",
            created_at=FIXED_NOW,
            next_attempt_at=FIXED_NOW + timedelta(minutes=5),
            now=FIXED_NOW + timedelta(seconds=10),
            monkeypatch=monkeypatch,
            max_delivery_age_seconds=10,
        )
        client.send.assert_not_awaited()
        assert persisted.failure_reason is WebhookFailureReason.age_exhausted

    async def test_retry_delay_at_delivery_deadline_fails_immediately(self, monkeypatch) -> None:
        persisted, _ = await _process_one(
            delivery_id="retry-past-age",
            response=_response(503),
            created_at=FIXED_NOW,
            now=FIXED_NOW,
            monkeypatch=monkeypatch,
            max_delivery_age_seconds=10,
            backoff_base=10,
        )
        assert persisted.status is WebhookDeliveryStatus.failed
        assert persisted.failure_reason is WebhookFailureReason.age_exhausted
        assert persisted.attempts == 1

    async def test_unexpected_dispatcher_failure_is_non_retryable_and_sanitized(
        self, monkeypatch
    ) -> None:
        outbox = MemoryWebhookOutboxStore()
        delivery = await _enqueue_memory_delivery(
            outbox, delivery_id="non-retryable", created_at=datetime.now(timezone.utc)
        )
        dispatcher = HttpWebhookDispatcher(outbox_store=outbox)
        monkeypatch.setattr(
            dispatcher, "send_once", AsyncMock(side_effect=ValueError("secret failure detail"))
        )

        await dispatcher._process_delivery(delivery)

        persisted = outbox.deliveries["non-retryable"]
        assert persisted.failure_reason is WebhookFailureReason.non_retryable_failure
        assert persisted.last_error == "Non-retryable dispatcher failure: ValueError"
        assert "secret failure detail" not in persisted.last_error


class TestRetryAfter:
    @pytest.mark.parametrize(
        ("status", "value", "expected_delay", "expected_action"),
        [
            (429, "17", 17, "accepted_delta_seconds"),
            (429, "0", 0.0, "accepted_delta_seconds"),
            (503, format_datetime(FIXED_NOW + timedelta(seconds=30)), 30, "accepted_http_date"),
        ],
    )
    def test_valid_retry_after_values(self, status, value, expected_delay, expected_action) -> None:
        delay, action = http_delivery.parse_retry_after(
            _response(status, headers={"Retry-After": value}), now=FIXED_NOW
        )
        assert delay == expected_delay
        assert action == expected_action

    @pytest.mark.parametrize(
        ("status", "value", "expected_action"),
        [
            (429, "bogus", "malformed"),
            (429, "-1", "malformed"),
            # Unicode digits arrive as UTF-8 header bytes; str.isdigit accepts them.
            (503, "\u00b2".encode(), "malformed"),
            (429, "\uff11\uff12".encode(), "malformed"),
            (429, "9" * 309, "out_of_range"),
            (503, "Fri, 10 Jul 2026 11:59:59 GMT", "past_http_date"),
            (500, "12", "inapplicable_status"),
        ],
    )
    def test_invalid_past_and_inapplicable_values_are_ignored(
        self, status, value, expected_action
    ) -> None:
        delay, action = http_delivery.parse_retry_after(
            _response(status, headers={"Retry-After": value}), now=FIXED_NOW
        )
        assert delay is None
        assert action == expected_action

    @pytest.mark.parametrize(
        ("status", "header_value", "expected_delay"),
        [
            (429, "17", 17),
            (503, "Fri, 10 Jul 2026 12:00:30 GMT", 30),
            (503, "\u00b2".encode(), 1),
            (429, "9" * 309, 1),
        ],
    )
    async def test_retry_after_controls_persisted_delay_or_falls_back_to_backoff(
        self, monkeypatch, status, header_value, expected_delay
    ) -> None:
        persisted, _ = await _process_one(
            delivery_id=f"retry-after-{status}-{expected_delay}",
            response=_response(status, headers={"Retry-After": header_value}),
            created_at=FIXED_NOW,
            now=FIXED_NOW,
            monkeypatch=monkeypatch,
            backoff_base=1,
        )
        assert persisted.status is WebhookDeliveryStatus.pending
        assert persisted.next_attempt_at == FIXED_NOW + timedelta(seconds=expected_delay)

    @pytest.mark.parametrize(
        ("header_value", "max_age"),
        [
            ("9" * 308, 86400),
            ("60", 30),
        ],
    )
    async def test_retry_after_beyond_maximum_age_exhausts_without_overflow(
        self, monkeypatch, header_value, max_age
    ) -> None:
        persisted, _ = await _process_one(
            delivery_id=f"retry-after-age-{max_age}",
            response=_response(503, headers={"Retry-After": header_value}),
            created_at=FIXED_NOW,
            now=FIXED_NOW,
            monkeypatch=monkeypatch,
            max_delivery_age_seconds=max_age,
        )
        assert persisted.status is WebhookDeliveryStatus.failed
        assert persisted.failure_reason is WebhookFailureReason.age_exhausted


class TestBoundedCoordinator:
    async def test_large_due_backlog_never_exceeds_concurrency_or_task_bound(self) -> None:
        now = datetime.now(timezone.utc)
        outbox = MemoryWebhookOutboxStore()
        for index in range(20):
            await _enqueue_memory_delivery(
                outbox,
                delivery_id=f"backlog-{index:02d}",
                created_at=now,
                next_attempt_at=now - timedelta(seconds=1),
            )
        release = asyncio.Event()
        active = max_active = 0

        async def _post(*_args, **_kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await release.wait()
                return _response()
            finally:
                active -= 1

        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: _mock_client(side_effect=_post),
            outbox_store=outbox,
            dispatch_concurrency=3,
            dispatch_batch_size=5,
        )

        await dispatcher.startup()
        await _wait_until(lambda: active == 3)

        assert max_active == 3
        assert len(dispatcher._background_tasks()) == 4
        assert len(dispatcher._scheduled_ids) <= 8
        release.set()
        await dispatcher.shutdown(timeout=2)
        assert max_active == 3

    async def test_future_backlog_creates_no_per_row_tasks(self) -> None:
        now = datetime.now(timezone.utc)
        outbox = MemoryWebhookOutboxStore()
        for index in range(100):
            await _enqueue_memory_delivery(
                outbox,
                delivery_id=f"future-{index:03d}",
                created_at=now,
                next_attempt_at=now + timedelta(hours=1),
            )
        dispatcher = HttpWebhookDispatcher(
            outbox_store=outbox, dispatch_concurrency=2, dispatch_batch_size=4
        )

        await dispatcher.startup()
        await asyncio.sleep(0.02)

        assert len(dispatcher._background_tasks()) == 3
        assert len(dispatcher._scheduled_ids) == 0
        await dispatcher.shutdown(timeout=1)

    async def test_coordinator_wakes_at_age_deadline_before_future_due_time(
        self, monkeypatch
    ) -> None:
        clock = [FIXED_NOW]
        monkeypatch.setattr("scrapeyard.webhook.dispatcher.utc_now", lambda: clock[0])
        outbox = MemoryWebhookOutboxStore()
        await _enqueue_memory_delivery(
            outbox,
            delivery_id="age-wakeup",
            created_at=FIXED_NOW,
            next_attempt_at=FIXED_NOW + timedelta(hours=1),
        )
        client = _mock_client()
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client,
            outbox_store=outbox,
            max_delivery_age_seconds=10,
            dispatch_concurrency=1,
            dispatch_batch_size=1,
        )

        await dispatcher.startup()
        await asyncio.sleep(0.02)
        clock[0] = FIXED_NOW + timedelta(seconds=10)
        dispatcher._wake_event.set()
        await _wait_until(lambda: outbox.deliveries["age-wakeup"].status is WebhookDeliveryStatus.failed)
        await dispatcher.shutdown(timeout=1)

        client.send.assert_not_awaited()
        assert outbox.deliveries["age-wakeup"].failure_reason is WebhookFailureReason.age_exhausted

    async def test_startup_due_queries_use_configured_batch_limit(self) -> None:
        class RecordingStore(MemoryWebhookOutboxStore):
            def __init__(self) -> None:
                super().__init__()
                self.due_limits: list[int] = []

            async def list_due_pending_headers(self, *, now, limit, exclude_ids=()):
                self.due_limits.append(limit)
                return await super().list_due_pending_headers(
                    now=now, limit=limit, exclude_ids=exclude_ids
                )

        outbox = RecordingStore()
        await _enqueue_memory_delivery(outbox, delivery_id="batch", created_at=datetime.now(timezone.utc))
        client = _mock_client()
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client,
            outbox_store=outbox,
            dispatch_concurrency=2,
            dispatch_batch_size=7,
        )

        await dispatcher.startup()
        await _wait_until(lambda: client.send.await_count == 1)
        await dispatcher.shutdown(timeout=1)

        assert set(outbox.due_limits) == {7}

    async def test_coordinator_clamps_past_due_idle_wakeup_to_nonzero_delay(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        now = datetime.now(timezone.utc)
        outbox.list_exhausted_pending_headers = AsyncMock(return_value=[])
        outbox.list_due_pending_headers = AsyncMock(return_value=[])
        outbox.next_pending_wakeup = AsyncMock(return_value=(now - timedelta(seconds=1), None))
        dispatcher = HttpWebhookDispatcher(
            outbox_store=outbox, dispatch_concurrency=1, dispatch_batch_size=1
        )
        dispatcher._queue = asyncio.Queue(maxsize=1)
        observed_timeouts: list[float | None] = []

        async def stop_after_wait(timeout: float | None) -> None:
            observed_timeouts.append(timeout)
            dispatcher._stopping = True

        dispatcher._wait_for_wake = stop_after_wait
        await dispatcher._coordinator_loop()

        assert observed_timeouts == [pytest.approx(0.05)]

    async def test_duplicate_durable_intent_does_not_dispatch_concurrently(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        release = asyncio.Event()
        active = max_active = 0

        async def _post(*_args, **_kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await release.wait()
            active -= 1
            return _response()

        client = _mock_client(side_effect=_post)
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client,
            outbox_store=outbox,
            dispatch_concurrency=2,
            dispatch_batch_size=2,
        )

        now = datetime.now(timezone.utc)
        await asyncio.gather(
            _enqueue_memory_delivery(outbox, delivery_id="same", created_at=now),
            _enqueue_memory_delivery(outbox, delivery_id="same", created_at=now),
        )
        await dispatcher.startup()
        await _wait_until(lambda: active == 1)
        assert max_active == 1
        release.set()
        await dispatcher.shutdown(timeout=1)
        assert client.send.await_count == 1

    @pytest.mark.parametrize("shutdown_timeout", [1.0, None])
    async def test_shutdown_drains_fast_batch_larger_than_worker_count(
        self, shutdown_timeout: float | None
    ) -> None:
        now = datetime.now(timezone.utc)
        outbox = MemoryWebhookOutboxStore()
        for index in range(3):
            await _enqueue_memory_delivery(outbox, delivery_id=f"drain-{index}", created_at=now)

        first_started = asyncio.Event()
        release_first = asyncio.Event()
        processed = 0

        async def _post(*_args, **_kwargs):
            nonlocal processed
            processed += 1
            if processed == 1:
                first_started.set()
                await release_first.wait()
            return _response()

        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: _mock_client(side_effect=_post),
            outbox_store=outbox,
            dispatch_concurrency=1,
            dispatch_batch_size=3,
        )

        await dispatcher.startup()
        await asyncio.wait_for(first_started.wait(), timeout=1)
        await _wait_until(lambda: len(dispatcher._scheduled_ids) == 3)
        shutdown = asyncio.create_task(dispatcher.shutdown(timeout=shutdown_timeout))
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.wait_for(shutdown, timeout=1)

        assert processed == 3
        assert all(
            d.status is WebhookDeliveryStatus.delivered for d in outbox.deliveries.values()
        )

    async def test_shutdown_cancellation_leaves_pending_and_restart_resumes_once(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        started = asyncio.Event()

        async def _blocked_post(*_args, **_kwargs):
            started.set()
            await asyncio.Event().wait()

        first = HttpWebhookDispatcher(
            client_factory=lambda: _mock_client(side_effect=_blocked_post),
            outbox_store=outbox,
            dispatch_concurrency=1,
            dispatch_batch_size=1,
            max_delivery_attempts=3,
        )
        await _enqueue_memory_delivery(outbox, delivery_id="shutdown", created_at=datetime.now(timezone.utc))
        await first.startup()
        await asyncio.wait_for(started.wait(), timeout=1)
        await first.shutdown(timeout=0.01)

        pending = outbox.deliveries["shutdown"]
        assert pending.status is WebhookDeliveryStatus.pending
        assert pending.attempts == 1

        success_client = _mock_client()
        second = HttpWebhookDispatcher(
            client_factory=lambda: success_client,
            outbox_store=outbox,
            dispatch_concurrency=1,
            dispatch_batch_size=1,
            max_delivery_attempts=3,
        )
        await second.startup()
        await _wait_until(lambda: outbox.deliveries["shutdown"].status is WebhookDeliveryStatus.delivered)
        await second.shutdown(timeout=1)

        success_client.send.assert_awaited_once()
        assert outbox.deliveries["shutdown"].attempts == 2

    async def test_shutdown_reports_and_retains_cancellation_resistant_worker(self) -> None:
        outbox = MemoryWebhookOutboxStore()
        await _enqueue_memory_delivery(
            outbox, delivery_id="stubborn-shutdown", created_at=datetime.now(timezone.utc)
        )
        cached_client = AsyncMock()
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: cached_client,
            outbox_store=outbox,
            dispatch_concurrency=1,
            dispatch_batch_size=1,
            client_cache_idle_ttl_seconds=3600,
        )
        leased_client = await dispatcher._client_pool.acquire("hooks.example.com")
        await dispatcher._client_pool.release("hooks.example.com", leased_client)
        started, release = asyncio.Event(), asyncio.Event()

        async def _stubborn_send(*_args, **_kwargs):
            await _wait_ignoring_cancellation(started, release)
            return WebhookDispatchResult(WebhookDispatchStatus.delivered)

        dispatcher.send_once = _stubborn_send
        await dispatcher.startup()
        await asyncio.wait_for(started.wait(), timeout=1)
        worker = dispatcher._worker_tasks[0]

        with pytest.raises(asyncio.TimeoutError, match="workers"):
            await dispatcher.shutdown(timeout=0.01)

        assert not worker.done()
        assert dispatcher._worker_tasks == [worker]
        assert worker in dispatcher._tasks
        assert len(dispatcher._scheduled_ids) == 1
        assert dispatcher.shutdown_pending is True
        assert len(dispatcher._client_pool._clients) == 1
        cached_client.aclose.assert_not_awaited()
        with pytest.raises(RuntimeError, match="previous shutdown"):
            await dispatcher.startup()

        release.set()
        await _wait_until(worker.done)
        assert outbox.deliveries["stubborn-shutdown"].status is WebhookDeliveryStatus.delivered

        await dispatcher.startup()
        await dispatcher.shutdown(timeout=1)
        cached_client.aclose.assert_awaited_once_with()
        assert dispatcher.shutdown_pending is False

    async def test_shutdown_tracks_cancellation_resistant_http_client_close(self) -> None:
        close_started, release = asyncio.Event(), asyncio.Event()
        async def resistant_close() -> None:
            await _wait_ignoring_cancellation(close_started, release)

        client = AsyncMock()
        client.aclose.side_effect = resistant_close
        dispatcher = HttpWebhookDispatcher(
            client_factory=lambda: client, client_cache_idle_ttl_seconds=3600
        )
        leased_client = await dispatcher._client_pool.acquire("hooks.example.com")
        await dispatcher._client_pool.release("hooks.example.com", leased_client)

        with pytest.raises(asyncio.TimeoutError, match="http_client"):
            await dispatcher.shutdown(timeout=0.005)

        assert close_started.is_set()
        assert dispatcher.shutdown_pending is True
        close_task = dispatcher._client_pool._close_task
        assert close_task is not None and not close_task.done()

        release.set()
        await _wait_until(close_task.done)
        await dispatcher.shutdown(timeout=1)
        assert dispatcher.shutdown_pending is False

    async def test_coordinator_store_failure_recovers(self, caplog) -> None:
        class FlakyStore(MemoryWebhookOutboxStore):
            def __init__(self) -> None:
                super().__init__()
                self.failed_once = False

            async def list_exhausted_pending_headers(self, **kwargs):
                if not self.failed_once:
                    self.failed_once = True
                    raise RuntimeError("sensitive database detail")
                return await super().list_exhausted_pending_headers(**kwargs)

        outbox = FlakyStore()
        await _enqueue_memory_delivery(outbox, delivery_id="recovery", created_at=datetime.now(timezone.utc))
        dispatcher = HttpWebhookDispatcher(
            client_factory=_mock_client,
            outbox_store=outbox,
            dispatch_concurrency=1,
            dispatch_batch_size=1,
        )

        await dispatcher.startup()
        await asyncio.sleep(0.02)
        dispatcher._wake_event.set()
        await _wait_until(lambda: outbox.deliveries["recovery"].status is WebhookDeliveryStatus.delivered)
        await dispatcher.shutdown(timeout=1)

        assert "error_type=RuntimeError" in caplog.text
        assert "sensitive database detail" not in caplog.text
