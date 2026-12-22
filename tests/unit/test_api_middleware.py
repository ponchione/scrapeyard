"""Unit tests for API middleware guards."""

from __future__ import annotations

import asyncio
import hashlib
import socket
from pathlib import Path

import pytest
import uvicorn
import yaml
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from scrapeyard.api.auth import APICredential, parse_api_credentials
from scrapeyard.api.middleware import (
    APIKeyAuthMiddleware,
    HostHeaderMiddleware,
    RateLimitMiddleware,
    RequestSizeLimitMiddleware,
)
from scrapeyard.common.request_hosts import parse_allowed_hosts


class ManualClock:
    def __init__(self, current: float = 100.0) -> None:
        self.current = current

    def __call__(self) -> float:
        return self.current


def _credentials(keys: set[str]) -> tuple[APICredential, ...]:
    return parse_api_credentials("", legacy_keys=keys)


def _rate_limited_app(
    *,
    requests: int = 2,
    window_seconds: float = 10.0,
    api_keys: set[str] | None = None,
    clock: ManualClock | None = None,
) -> FastAPI:
    app = FastAPI()

    @app.get("/limited")
    async def limited() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        RateLimitMiddleware,
        requests=requests,
        window_seconds=window_seconds,
        credentials=_credentials(api_keys or set()),
        exempt_paths={"/health"},
        clock=clock,
    )
    return app


def _size_limited_app(*, max_bytes: int = 3) -> FastAPI:
    app = FastAPI()

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        body = await request.body()
        return {"len": len(body)}

    app.add_middleware(RequestSizeLimitMiddleware, max_bytes=max_bytes)
    return app


def _auth_app(*, keys: set[str]) -> FastAPI:
    app = FastAPI()

    @app.get("/protected")
    async def protected(request: Request) -> dict[str, object]:
        return {
            "ok": True,
            "caller_identity": getattr(request.state, "caller_identity", None),
        }

    app.add_middleware(
        APIKeyAuthMiddleware,
        credentials=_credentials(keys),
    )
    return app


@pytest.mark.asyncio
async def test_rate_limit_rejects_after_configured_requests_and_sets_retry_after() -> None:
    clock = ManualClock()
    app = _rate_limited_app(requests=2, window_seconds=10.0, clock=clock)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/limited")).status_code == 200
        assert (await client.get("/limited")).status_code == 200
        response = await client.get("/limited")

    assert response.status_code == 429
    assert response.json() == {
        "error": "Rate limit exceeded",
        "code": "rate_limited",
        "status_code": 429,
        "details": [],
    }
    assert response.headers["retry-after"] == "10"


@pytest.mark.asyncio
async def test_rate_limit_window_expires_old_requests() -> None:
    clock = ManualClock()
    app = _rate_limited_app(requests=1, window_seconds=10.0, clock=clock)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/limited")).status_code == 200
        assert (await client.get("/limited")).status_code == 429
        clock.current += 10.1
        assert (await client.get("/limited")).status_code == 200


@pytest.mark.asyncio
async def test_rate_limit_prunes_expired_client_buckets() -> None:
    async def app(_scope, _receive, _send) -> None:
        return None

    clock = ManualClock()
    middleware = RateLimitMiddleware(app, requests=10, window_seconds=10.0, clock=clock)

    assert middleware._record_or_reject("ip:one", clock()) is None
    assert middleware._record_or_reject("ip:two", clock()) is None
    assert set(middleware._requests_by_key) == {"ip:one", "ip:two"}

    clock.current += 10.1
    assert middleware._record_or_reject("ip:three", clock()) is None

    assert set(middleware._requests_by_key) == {"ip:three"}


@pytest.mark.asyncio
async def test_rate_limit_refuses_new_bucket_at_cardinality_ceiling() -> None:
    async def app(_scope, _receive, _send) -> None:
        return None

    clock = ManualClock()
    middleware = RateLimitMiddleware(
        app,
        requests=10,
        window_seconds=10.0,
        clock=clock,
        max_keys=2,
    )

    assert middleware._record_or_reject("ip:one", clock()) is None
    assert middleware._record_or_reject("ip:two", clock()) is None
    assert middleware._record_or_reject("ip:three", clock()) == 10.0
    assert set(middleware._requests_by_key) == {"ip:one", "ip:two"}

    clock.current += 10.1
    assert middleware._record_or_reject("ip:three", clock()) is None
    assert set(middleware._requests_by_key) == {"ip:three"}


@pytest.mark.asyncio
async def test_rate_limit_uses_valid_api_key_before_client_ip() -> None:
    clock = ManualClock()
    app = _rate_limited_app(
        requests=1,
        window_seconds=10.0,
        api_keys={"key-a", "key-b"},
        clock=clock,
    )
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/limited", headers={"X-API-Key": "key-a"})).status_code == 200
        assert (await client.get("/limited", headers={"X-API-Key": "key-a"})).status_code == 429
        assert (await client.get("/limited", headers={"X-API-Key": "key-b"})).status_code == 200


@pytest.mark.asyncio
async def test_rate_limit_invalid_api_keys_fall_back_to_client_ip() -> None:
    clock = ManualClock()
    app = _rate_limited_app(requests=1, window_seconds=10.0, api_keys={"real-key"}, clock=clock)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/limited", headers={"X-API-Key": "bad-a"})).status_code == 200
        response = await client.get("/limited", headers={"X-API-Key": "bad-b"})

    assert response.status_code == 429


@pytest.mark.asyncio
async def test_rate_limit_duplicate_api_key_headers_fall_back_to_client_ip() -> None:
    clock = ManualClock()
    app = _rate_limited_app(requests=1, window_seconds=10.0, api_keys={"key-a"}, clock=clock)
    transport = ASGITransport(app=app)

    duplicate_headers = [("X-API-Key", "key-a"), ("X-API-Key", "key-a")]
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/limited", headers=duplicate_headers)).status_code == 200
        assert (await client.get("/limited", headers=duplicate_headers)).status_code == 429
        assert (await client.get("/limited", headers={"X-API-Key": "key-a"})).status_code == 200


@pytest.mark.asyncio
async def test_api_key_validation_treats_non_ascii_input_as_invalid() -> None:
    app = _auth_app(keys={"key"})
    responses: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        responses.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/protected",
        "raw_path": b"/protected",
        "query_string": b"",
        "headers": [(b"x-api-key", "kéy".encode("latin-1"))],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)

    start = next(msg for msg in responses if msg["type"] == "http.response.start")
    assert start["status"] == 401


@pytest.mark.asyncio
async def test_auth_rejects_duplicate_api_key_headers() -> None:
    transport = ASGITransport(app=_auth_app(keys={"secret"}))
    duplicate_headers = [("X-API-Key", "secret"), ("X-API-Key", "secret")]

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/protected", headers=duplicate_headers)

    assert response.status_code == 400
    assert response.json() == {
        "error": "Invalid X-API-Key",
        "code": "bad_request",
        "status_code": 400,
        "details": [],
    }


@pytest.mark.asyncio
async def test_auth_attaches_api_key_digest_identity_without_plaintext() -> None:
    transport = ASGITransport(app=_auth_app(keys={"secret"}))

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/protected", headers={"X-API-Key": "secret"})

    assert response.status_code == 200
    assert response.json()["caller_identity"] == (
        "legacy-sha256:" + hashlib.sha256(b"secret").hexdigest()
    )
    assert "secret" not in response.json()["caller_identity"]


@pytest.mark.asyncio
async def test_auth_disabled_attaches_shared_unauthenticated_identity() -> None:
    transport = ASGITransport(app=_auth_app(keys=set()))

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/protected")

    assert response.status_code == 200
    assert response.json()["caller_identity"] == "local-development"


@pytest.mark.asyncio
async def test_auth_failure_monitoring_counts_duplicate_and_invalid_headers(caplog) -> None:
    middleware = APIKeyAuthMiddleware(_auth_app(keys=set()), credentials=_credentials({"valid-secret"}))
    transport = ASGITransport(app=middleware)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        invalid = await client.get(
            "/protected",
            headers={"X-API-Key": "invalid-secret"},
        )
        duplicate = await client.get(
            "/protected",
            headers=[("X-API-Key", "valid-secret"), ("X-API-Key", "valid-secret")],
        )

    assert invalid.status_code == 401
    assert duplicate.status_code == 400
    assert middleware.failed_auth_attempts == 2
    assert "reason=invalid" in caplog.text
    assert "reason=duplicate_header" in caplog.text
    assert "invalid-secret" not in caplog.text
    assert "valid-secret" not in caplog.text


@pytest.mark.asyncio
async def test_rate_limit_exempt_paths_are_not_limited_or_counted() -> None:
    clock = ManualClock()
    app = _rate_limited_app(requests=1, window_seconds=10.0, clock=clock)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/limited")).status_code == 200
        assert (await client.get("/limited")).status_code == 429


@pytest.mark.asyncio
async def test_size_limit_rejects_declared_oversized_body() -> None:
    transport = ASGITransport(app=_size_limited_app(max_bytes=3))

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/echo", content=b"abcd")

    assert response.status_code == 413
    assert response.json() == {
        "error": "Request body too large",
        "code": "request_too_large",
        "status_code": 413,
        "details": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        [(b"content-length", b"-1")],
        [(b"content-length", b"")],
        [(b"content-length", b"+1")],
        [(b"content-length", b" 1")],
        [(b"content-length", b"1 ")],
        [(b"content-length", b"1.0")],
        [(b"content-length", b"1"), (b"content-length", b"1")],
    ],
)
async def test_size_limit_rejects_malformed_or_duplicate_content_length(
    headers: list[tuple[bytes, bytes]],
) -> None:
    app_called = False

    async def app(_scope, _receive, _send):
        nonlocal app_called
        app_called = True

    middleware = RequestSizeLimitMiddleware(app, max_bytes=3)
    messages = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    await middleware(
        {"type": "http", "method": "POST", "path": "/echo", "headers": headers},
        receive,
        send,
    )

    assert app_called is False
    assert messages[0]["status"] == 400


@pytest.mark.asyncio
async def test_size_limit_rejects_streaming_oversized_body() -> None:
    async def chunks():
        yield b"ab"
        yield b"cd"

    transport = ASGITransport(app=_size_limited_app(max_bytes=3))

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/echo", content=chunks())

    assert response.status_code == 413
    assert response.json() == {
        "error": "Request body too large",
        "code": "request_too_large",
        "status_code": 413,
        "details": [],
    }


def _host_checked_app(allowed: str) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.add_middleware(HostHeaderMiddleware, allowed_hosts=parse_allowed_hosts(allowed))
    return app


async def _health_with_host(
    app: FastAPI,
    *hosts: str,
    server: tuple[str, int] = ("172.30.0.250", 8420),
    client: tuple[str, int] = ("172.30.0.1", 40000),
) -> tuple[int, str]:
    # Built by hand: an HTTP client always sends exactly one Host.
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/health",
        "raw_path": b"/health",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", host.encode()) for host in hosts],
        "client": client,
        "server": server,
    }
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return status, body.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    ["scrapeyard.example", "Scrapeyard.EXAMPLE.:443", "127.0.0.1:8420", "[::1]", "[0:0::1]:8420"],
)
async def test_host_check_admits_the_names_the_deployment_gives(host: str) -> None:
    app = _host_checked_app("scrapeyard.example, 127.0.0.1, [::1]")

    assert await _health_with_host(app, host) == (200, '{"status":"ok"}')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosts",
    [
        # A name that rebinds to the container's loopback, as a browser sends it.
        ("rebind-1234.attacker.example:8420",),
        # Neither a suffix nor a prefix of an allowed name is that name.
        ("notscrapeyard.example",),
        ("scrapeyard.example.attacker.example",),
        ("127.0.0.10",),
        ("127.0.0.1:8420:1",),
        ("127.0.0.1:port",),
        ("::1",),
        ("[::2]:8420",),
        ("scrape yard.example",),
        # No Host, and two of them, the second one allowed.
        (),
        ("attacker.example", "scrapeyard.example"),
    ],
)
async def test_host_check_refuses_any_other_host_before_the_application(hosts: tuple[str, ...]) -> None:
    app = _host_checked_app("scrapeyard.example,127.0.0.1")

    status, body = await _health_with_host(app, *hosts)

    assert status == 400
    assert "Invalid Host header" in body
    assert "ok" not in body


@pytest.mark.asyncio
async def test_host_check_is_off_without_a_list() -> None:
    app = _host_checked_app("")

    assert await _health_with_host(app, "rebind-1234.attacker.example:8420") == (200, '{"status":"ok"}')
    assert (await _health_with_host(app))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server", "client"),
    [
        # Over loopback, whatever client X-Forwarded-For made of it.
        (("127.0.0.1", 8420), ("127.0.0.1", 51000)),
        (("127.0.0.1", 8420), ("203.0.113.5", 0)),
        # From the container's own bridge address to itself.
        (("172.30.0.250", 8420), ("172.30.0.250", 51000)),
        (("::ffff:172.30.0.250", 8420), ("172.30.0.250", 51000)),
    ],
)
async def test_host_check_refuses_an_allowed_public_name_from_inside_the_container(server, client) -> None:
    # A proxy name that rebinds to the container sends its target's Host.
    app = _host_checked_app("scrapeyard.example,127.0.0.1,localhost")

    status, body = await _health_with_host(app, "scrapeyard.example", server=server, client=client)

    assert status == 400 and "ok" not in body
    # The container's own health check and the backup name loopback.
    for loopback in ("127.0.0.1:8420", "localhost"):
        assert (await _health_with_host(app, loopback, server=server, client=client))[0] == 200


@pytest.mark.asyncio
async def test_host_check_admits_an_allowed_name_from_another_address() -> None:
    app = _host_checked_app("scrapeyard.example,127.0.0.1")

    # Through the tunnel's connector on the host, and from a neighbour container.
    for client in (("172.30.0.1", 40000), ("172.30.0.7", 40000)):
        assert (await _health_with_host(app, "scrapeyard.example", client=client))[0] == 200


@pytest.mark.asyncio
async def test_h11_header_limit_rejects_oversized_pre_auth_headers_before_middleware() -> None:
    compose = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
    command = compose["services"]["scrapeyard"]["command"]
    assert command[command.index("--http") + 1] == "h11"
    limit = int(command[command.index("--h11-max-incomplete-event-size") + 1])
    assert limit == 32768

    auth_app = _auth_app(keys={"secret"})
    middleware_calls = 0

    async def tracked_app(scope, receive, send) -> None:
        nonlocal middleware_calls
        middleware_calls += 1
        await auth_app(scope, receive, send)

    server = uvicorn.Server(
        uvicorn.Config(
            tracked_app,
            host="127.0.0.1",
            port=0,
            http="h11",
            h11_max_incomplete_event_size=limit,
            ws="none",
            lifespan="off",
            log_level="critical",
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            assert not serving.done(), serving.exception()
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()

        async def send_raw(payload: bytes) -> bytes:
            with socket.socket() as client:
                client.setblocking(False)
                await loop.sock_connect(client, ("127.0.0.1", port))
                try:
                    await loop.sock_sendall(client, payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                chunks: list[bytes] = []
                while chunk := await asyncio.wait_for(loop.sock_recv(client, 4096), timeout=5):
                    chunks.append(chunk)
                    if b"\r\n\r\n" in b"".join(chunks):
                        break
                return b"".join(chunks)

        # Typical request headers (including Cloudflare Access JWT size) reach auth.
        normal_headers = (
            b"GET /protected HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Connection: close\r\n"
            b"Cf-Access-Jwt-Assertion: " + b"a" * 4096 + b"\r\n\r\n"
        )
        normal_response = await send_raw(normal_headers)
        assert normal_response.startswith(b"HTTP/1.1 401")
        assert middleware_calls == 1

        # Pre-auth incomplete header block over 32 KiB is rejected by h11 with 400
        # before the header terminator arrives and before auth/middleware runs.
        oversized_headers = (
            b"GET /protected HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"X-API-Key: secret\r\n"
            b"Connection: close\r\n"
            b"X-Oversized: " + b"a" * (limit + 1024) + b"\r\n"
        )
        assert len(oversized_headers) > limit
        oversized_response = await send_raw(oversized_headers)
        assert oversized_response.startswith(b"HTTP/1.1 400")
        assert middleware_calls == 1
    finally:
        server.should_exit = server.force_exit = True
        await asyncio.wait_for(serving, timeout=5)
