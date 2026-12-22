"""Live-socket regression tests for bounded production basic fetches."""

from __future__ import annotations

import asyncio
import functools
import gzip
import random
import threading
import time
import tracemalloc
import zlib
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import brotli
import httpcore
import httpx
import pytest
import zstandard
from scrapling import Fetcher

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.config.schema import RetryConfig, TargetConfig
from scrapeyard.engine.basic_fetch import fetch_streaming_response
from scrapeyard.engine.scraper import scrape_target
from scrapeyard.engine.url_guard import ResolvedPublicURL
from scrapeyard.models.job import ErrorType
from scrapeyard.runtime.metrics import REGISTRY
from tests.factories import make_budget


def _budget(*, fetched_bytes: int = 1024, duration: float = 5) -> RunBudget:
    return make_budget(
        max_duration_seconds=duration,
        max_fetched_bytes=fetched_bytes,
        max_extracted_records=100,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=1024,
    )


async def _request_url(handler) -> tuple[asyncio.AbstractServer, str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/"


async def _read_request(reader: asyncio.StreamReader) -> None:
    await reader.readuntil(b"\r\n\r\n")


def _retry_metric(outcome: str) -> float:
    return REGISTRY.get_sample_value(
        "scrapeyard_retries_total",
        {"subsystem": "scrape", "outcome": outcome},
    ) or 0.0


def _patch_resolved_target(
    monkeypatch: pytest.MonkeyPatch,
    *,
    connect_url: str = "http://93.184.216.34/products",
    host: str = "example.test",
    stub_endpoint_asserts: bool = False,
) -> TargetConfig:
    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda _url: ResolvedPublicURL(connect_url, host, host),
    )
    if stub_endpoint_asserts:
        monkeypatch.setattr("scrapeyard.engine.scraper._assert_connection_endpoint", AsyncMock())
        monkeypatch.setattr("scrapeyard.engine.scraper._assert_fetch_url", AsyncMock())
    return TargetConfig.model_validate(
        {"url": f"http://{host}/products", "selectors": {"title": "h1"}}
    )


@pytest.mark.asyncio
async def test_valueless_response_cookie_is_normalized_in_metadata() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_request(reader)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Set-Cookie: flag\r\n"
                b"Content-Length: 2\r\n"
                b"Connection: close\r\n\r\nok"
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, url = await _request_url(handler)
    try:
        response = await fetch_streaming_response(Fetcher, url, {"timeout": 5}, budget=None)
    finally:
        server.close()
        await server.wait_closed()

    assert response.cookies == {"flag": ""}


@pytest.mark.parametrize("proxy_url", [None, "http://proxy.example:8080"])
async def test_one_configured_attempt_makes_one_physical_connection(
    monkeypatch,
    tmp_path,
    proxy_url,
) -> None:
    attempts = 0

    async def fail_connect(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise httpcore.ConnectError("synthetic connection failure")

    target = _patch_resolved_target(monkeypatch, stub_endpoint_asserts=True)
    limiter = AsyncMock()
    scheduled_before = _retry_metric("scheduled")
    exhausted_before = _retry_metric("exhausted")

    with patch("httpcore._backends.auto.AutoBackend.connect_tcp", new=fail_connect):
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=1),
            adaptive_dir=str(tmp_path),
            proxy_url=proxy_url,
            rate_limiter=limiter,
            domain_rate_limit=7,
        )

    assert attempts == 1
    assert result.error_type is ErrorType.network_error
    limiter.acquire.assert_awaited_once_with("example.test", 7)
    assert _retry_metric("scheduled") - scheduled_before == 0
    assert _retry_metric("exhausted") - exhausted_before == 1


@pytest.mark.parametrize("proxy_url", [None, "http://proxy.example:8080"])
async def test_connection_retries_reenter_full_service_policy(
    monkeypatch,
    tmp_path,
    proxy_url,
) -> None:
    attempts = 0

    async def fail_connect(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise httpcore.ConnectError("synthetic connection failure")

    target = _patch_resolved_target(monkeypatch, stub_endpoint_asserts=True)
    limiter = AsyncMock()
    cancellation_guard = AsyncMock()
    budget = _budget(duration=30)
    budget.sleep = AsyncMock()
    scheduled_before = _retry_metric("scheduled")
    exhausted_before = _retry_metric("exhausted")

    with patch("httpcore._backends.auto.AutoBackend.connect_tcp", new=fail_connect):
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=3, backoff="exponential"),
            adaptive_dir=str(tmp_path),
            proxy_url=proxy_url,
            budget=budget,
            cancellation_guard=cancellation_guard,
            rate_limiter=limiter,
            domain_rate_limit=7,
        )

    assert attempts == 3
    assert result.error_type is ErrorType.network_error
    assert limiter.acquire.await_args_list == [call("example.test", 7)] * 3
    assert budget.sleep.await_args_list == [call(1.0), call(2.0)]
    checkpoint_names = [item.args[0] for item in cancellation_guard.await_args_list]
    assert checkpoint_names.count("before_retry_attempt") == 3
    assert checkpoint_names.count("before_rate_limit_wait") == 3
    assert checkpoint_names.count("after_rate_limit_wait") == 3
    assert checkpoint_names.count("before_retry_backoff") == 2
    assert checkpoint_names.count("after_retry_backoff") == 2
    assert _retry_metric("scheduled") - scheduled_before == 2
    assert _retry_metric("exhausted") - exhausted_before == 1


async def test_streaming_response_reset_retries_and_later_attempt_succeeds(
    monkeypatch,
) -> None:
    attempts = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal attempts
        attempts += 1
        try:
            await _read_request(reader)
            if attempts == 1:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n"
                    b"<h1>interrupted"
                )
            else:
                body = b"<h1>ok</h1>"
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, connect_url = await _request_url(handler)
    target = _patch_resolved_target(monkeypatch, connect_url=connect_url, host="origin.example")
    limiter = AsyncMock()
    cancellation_guard = AsyncMock()
    budget = _budget(duration=30)
    budget.sleep = AsyncMock()
    try:
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=2, backoff_max=0),
            adaptive_dir="/tmp/adaptive",
            budget=budget,
            cancellation_guard=cancellation_guard,
            rate_limiter=limiter,
            domain_rate_limit=3,
        )
    finally:
        server.close()
        await server.wait_closed()

    assert result.status == "success"
    assert [record["title"] for record in result.data] == ["ok"]
    assert attempts == 2
    assert limiter.acquire.await_args_list == [call("origin.example", 3)] * 2
    assert budget.sleep.await_args_list == [call(0)]
    checkpoint_names = [item.args[0] for item in cancellation_guard.await_args_list]
    assert checkpoint_names.count("before_retry_attempt") == 2
    assert checkpoint_names.count("before_rate_limit_wait") == 2


async def test_chunked_body_stops_at_live_byte_ceiling() -> None:
    connection_closed = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_request(reader)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/html\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            for chunk in (b"abc", b"def", b"ghi"):
                writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                await writer.drain()
                await asyncio.sleep(0)
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()
            connection_closed.set()

    server, url = await _request_url(handler)
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await fetch_streaming_response(
                Fetcher,
                url,
                {"timeout": 2, "stealthy_headers": False},
                budget=_budget(fetched_bytes=5),
            )
        await asyncio.wait_for(connection_closed.wait(), timeout=1)
    finally:
        server.close()
        await server.wait_closed()

    assert exc_info.value.limit_name is BudgetLimitName.fetched_bytes
    assert exc_info.value.observed_amount > 5


@pytest.mark.parametrize(
    ("charset", "heading", "expected"),
    [
        ("utf-7", b"+2AA- scope", "+2AA- scope"),
        ("unicode_escape", b"\\ud800 scope", "\\ud800 scope"),
        ("raw_unicode_escape", b"\\udfff scope", "\\udfff scope"),
        ("idna", b"scope", "scope"),
        ("undefined", b"scope", "scope"),
        ("zlib", b"scope", "scope"),
        ("iso-8859-1", b"caf\xe9", "caf\xe9"),
        ("utf-7", b"caf+AOk-", "caf\xe9"),
        ("punycode", b"scope", "scope"),
        (None, b"\x80 9.99", "\u20ac 9.99"),
        (None, "\u20ac 9.99".encode(), "\u20ac 9.99"),
    ],
    ids=[
        "utf-7-surrogate", "unicode-escape", "raw-unicode-escape", "idna", "undefined",
        "zlib", "latin-1", "utf-7-text", "punycode", "meta", "utf-8-despite-meta",
    ],
)
async def test_page_is_decoded_as_declared_or_as_utf8(
    charset: str | None, heading: bytes, expected: str
) -> None:
    body = (
        b"<html><head><meta charset='windows-1252'></head><body><h1>"
        + heading + b"</h1></body></html>"
    )
    content_type = "text/html" + ("" if charset is None else f"; charset={charset}")

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            + f"Content-Type: {content_type}\r\n".encode()
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()

    server, url = await _request_url(handler)
    try:
        page = await fetch_streaming_response(
            Fetcher, url, {"timeout": 2, "stealthy_headers": False}, budget=_budget(),
        )
    finally:
        server.close()
        await server.wait_closed()

    titles = [str(title) for title in page.css("h1::text")]
    assert titles == [expected]
    titles[0].encode("utf-8")


async def test_oversized_content_length_is_rejected_before_body_read() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_request(reader)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\n")
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, url = await _request_url(handler)
    budget = _budget(fetched_bytes=8)
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await fetch_streaming_response(
                Fetcher,
                url,
                {"timeout": 2, "stealthy_headers": False},
                budget=budget,
            )
    finally:
        server.close()
        await server.wait_closed()

    assert exc_info.value.observed_amount == 999
    assert budget.fetched_bytes == 0


async def test_decoded_body_crosses_ceiling_despite_small_content_length() -> None:
    body = b"x" * 4096
    encoded = gzip.compress(body)
    assert len(encoded) < len(body)

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_request(reader)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Encoding: gzip\r\n"
                + f"Content-Length: {len(encoded)}\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, url = await _request_url(handler)
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await fetch_streaming_response(
                Fetcher,
                url,
                {"timeout": 2, "stealthy_headers": False},
                budget=_budget(fetched_bytes=len(encoded) + 1),
            )
    finally:
        server.close()
        await server.wait_closed()

    assert exc_info.value.limit_name is BudgetLimitName.fetched_bytes
    assert exc_info.value.observed_amount == len(body)


_CODINGS = pytest.mark.parametrize(
    ("coding", "encode"),
    [
        ("gzip", gzip.compress),
        ("deflate", zlib.compress),
        ("br", lambda body: brotli.compress(body, quality=5)),
        ("zstd", lambda body: zstandard.ZstdCompressor().compress(body)),
        ("gzip, gzip", lambda body: gzip.compress(gzip.compress(body))),
        ("deflate", lambda body: zlib.compress(body, wbits=-zlib.MAX_WBITS)),
        ("zstd", lambda body: b"".join(
            zstandard.ZstdCompressor().compress(half)
            for half in (body[: len(body) // 2], body[len(body) // 2 :])
        )),
    ],
    ids=["gzip", "deflate", "br", "zstd", "gzip-in-gzip", "raw-deflate", "zstd-two-frames"],
)


async def _serve_encoded(coding: str, encoded: bytes) -> tuple[asyncio.AbstractServer, str]:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_request(reader)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                + f"Content-Encoding: {coding}\r\n".encode()
                + f"Content-Length: {len(encoded)}\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    return await _request_url(handler)


@_CODINGS
async def test_compressed_page_decodes_whole(coding, encode) -> None:
    rng = random.Random(0)
    page = b"<html><body>" + b"".join(
        b"<p>%d %s</p>" % (index, rng.randbytes(24).hex().encode())
        for index in range(2_000)
    ) + b"</body></html>"

    # Under stacked codings what the outer one hands the inner one counts too.
    handed_on = len(gzip.compress(page)) if coding == "gzip, gzip" else 0
    server, url = await _serve_encoded(coding, encode(page))
    try:
        response = await fetch_streaming_response(
            Fetcher,
            url,
            {"timeout": 5, "stealthy_headers": False},
            budget=_budget(fetched_bytes=len(page) + handed_on),
        )
    finally:
        server.close()
        await server.wait_closed()

    assert response.body == page.decode()


async def test_page_is_parsed_off_the_event_loop(monkeypatch) -> None:
    # Parsing takes about 14 ms per MiB; on the loop a large page stalls every
    # other run and the API with it.
    from scrapeyard.engine import basic_fetch

    parsed_on: list[threading.Thread] = []

    class RecordingResponse(basic_fetch.Response):
        def __init__(self, *args, **kwargs) -> None:
            parsed_on.append(threading.current_thread())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(basic_fetch, "Response", RecordingResponse)
    page = b"<html><body><h1>off the loop</h1></body></html>"
    server, url = await _serve_encoded("identity", page)
    try:
        response = await fetch_streaming_response(
            Fetcher, url, {"timeout": 5, "stealthy_headers": False}, budget=_budget(),
        )
    finally:
        server.close()
        await server.wait_closed()

    assert response.css_first("h1::text") == "off the loop"
    assert parsed_on and threading.current_thread() not in parsed_on


async def test_busy_run_threads_do_not_time_out_a_page_that_has_arrived(monkeypatch) -> None:
    # The request's timeout ends at its last body byte; waiting for a thread
    # to parse the page is not the server's slowness, and must not refetch it.
    from scrapeyard.common.run_threads import RunThreadPool

    pool = RunThreadPool(1)
    monkeypatch.setattr(
        "scrapeyard.api.dependencies.get_run_thread_pool", functools.cache(lambda: pool)
    )
    busy = asyncio.ensure_future(pool.run(time.sleep, 0.2))
    server, url = await _serve_encoded("identity", b"<html><body><h1>arrived</h1></body></html>")
    try:
        response = await fetch_streaming_response(
            Fetcher, url, {"timeout": 0.06, "stealthy_headers": False}, budget=_budget(),
        )
    finally:
        server.close()
        await server.wait_closed()
        await busy
        pool.shutdown()

    assert response.css_first("h1::text") == "arrived"


@_CODINGS
async def test_compressed_body_is_charged_as_it_inflates(coding, encode) -> None:
    # 8 MiB of zeros compresses to a few dozen bytes. Decoded a network read at a time,
    # the whole of it would sit in memory before the budget saw any of it.
    inflated = b"\0" * (8 * 1024 * 1024)
    encoded = encode(inflated)
    del inflated

    server, url = await _serve_encoded(coding, encoded)
    tracemalloc.start()
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await fetch_streaming_response(
                Fetcher,
                url,
                {"timeout": 5, "stealthy_headers": False},
                budget=_budget(fetched_bytes=128 * 1024),
            )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        server.close()
        await server.wait_closed()

    assert exc_info.value.limit_name is BudgetLimitName.fetched_bytes
    assert peak < 4 * 1024 * 1024


@pytest.mark.parametrize(
    "inner",
    [
        lambda size: gzip.compress(b"<p>ok</p>") + b"\0" * size,
        # Empty stored blocks: a stream that inflates to nothing and never ends.
        lambda size: gzip.compress(b"")[:10] + b"\0\0\0\xff\xff" * (size // 5),
    ],
    ids=["after-the-end", "empty-blocks"],
)
async def test_what_one_coding_hands_the_next_is_charged(inner) -> None:
    # The inner gzip yields next to nothing, so only the body's few bytes were
    # charged while the outer one inflated 8 MiB; zlib also kept all that
    # followed an ended stream, copying it on every read.
    encoded = gzip.compress(inner(8 * 1024 * 1024))

    server, url = await _serve_encoded("gzip, gzip", encoded)
    tracemalloc.start()
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await fetch_streaming_response(
                Fetcher,
                url,
                {"timeout": 5, "stealthy_headers": False},
                budget=_budget(fetched_bytes=128 * 1024),
            )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        server.close()
        await server.wait_closed()

    assert exc_info.value.limit_name is BudgetLimitName.fetched_bytes
    assert peak < 4 * 1024 * 1024


@pytest.mark.parametrize(
    ("coding", "encoded"),
    [
        ("gzip, gzip, gzip, gzip, gzip", b"\x1f\x8b"),
        ("zstd", zstandard.ZstdCompressor().compress(b"x" * 4096)[:-4]),
        ("br", b"\xff\xff\xff not brotli"),
    ],
    ids=["five-codings", "truncated-zstd", "corrupt-br"],
)
async def test_body_that_cannot_be_decoded_fails_as_a_decoding_error(coding, encoded) -> None:
    server, url = await _serve_encoded(coding, encoded)
    try:
        with pytest.raises(httpx.DecodingError):
            await fetch_streaming_response(
                Fetcher, url, {"timeout": 5, "stealthy_headers": False}, budget=_budget(),
            )
    finally:
        server.close()
        await server.wait_closed()


async def test_slow_continuous_body_closes_socket_before_deadline_error_returns() -> None:
    connection_closed = asyncio.Event()
    chunks_sent = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal chunks_sent
        try:
            await _read_request(reader)
            writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()
            for _ in range(100):
                writer.write(b"1\r\nx\r\n")
                await writer.drain()
                chunks_sent += 1
                await asyncio.sleep(0.03)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()
            connection_closed.set()

    server, url = await _request_url(handler)
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await fetch_streaming_response(
                Fetcher,
                url,
                {"timeout": 1, "stealthy_headers": False},
                budget=_budget(duration=0.12),
            )
        await asyncio.wait_for(connection_closed.wait(), timeout=1)
        sent_at_return = chunks_sent
        await asyncio.sleep(0.04)
    finally:
        server.close()
        await server.wait_closed()

    assert exc_info.value.limit_name is BudgetLimitName.run_duration_seconds
    assert chunks_sent == sent_at_return
    assert chunks_sent < 100


def _trickling_handler(prefix: bytes, unit: bytes, closed: asyncio.Event):
    """Answer with *prefix*, then send *unit* every 50 ms so no read ever stalls."""

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_request(reader)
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
            closed.set()

    return handler


@pytest.mark.parametrize(
    ("prefix", "unit", "with_budget"),
    [
        (b"HTTP/1.1 200 OK\r\nX-Trickle: ", b"a", True),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"1\r\nx\r\n", True),
        (b"HTTP/1.1 200 OK\r\nX-Trickle: ", b"a", False),
    ],
    ids=["headers", "body", "no-budget"],
)
async def test_trickled_response_times_out_at_the_total_timeout(
    prefix, unit, with_budget
) -> None:
    connection_closed = asyncio.Event()
    server, url = await _request_url(_trickling_handler(prefix, unit, connection_closed))
    started = time.monotonic()
    try:
        with pytest.raises(httpx.TimeoutException, match="total timeout"):
            await asyncio.wait_for(
                fetch_streaming_response(
                    Fetcher,
                    url,
                    {"timeout": 0.08, "stealthy_headers": False},
                    budget=_budget(fetched_bytes=1 << 20, duration=30) if with_budget else None,
                ),
                timeout=5,
            )
        elapsed = time.monotonic() - started
        await asyncio.wait_for(connection_closed.wait(), timeout=1)
    finally:
        server.close()
        await server.wait_closed()

    assert 0.07 <= elapsed < 2


async def test_trickled_basic_fetch_fails_the_target_as_timeout(monkeypatch, tmp_path) -> None:
    connection_closed = asyncio.Event()
    server, connect_url = await _request_url(
        _trickling_handler(b"HTTP/1.1 200 OK\r\nX-Trickle: ", b"a", connection_closed)
    )
    target = _patch_resolved_target(monkeypatch, connect_url=connect_url, host="origin.example")
    monkeypatch.setattr(
        "scrapeyard.engine.scraper.get_settings",
        lambda: SimpleNamespace(basic_fetch_timeout_seconds=0.08, adaptive_dir=str(tmp_path)),
    )
    try:
        result = await asyncio.wait_for(
            scrape_target(
                target,
                adaptive=False,
                retry=RetryConfig(max_attempts=1),
                adaptive_dir=str(tmp_path),
                budget=_budget(duration=30),
            ),
            timeout=5,
        )
    finally:
        server.close()
        await server.wait_closed()

    assert result.error_type is ErrorType.timeout
    assert "total timeout" in (result.error_detail or "")


async def test_run_deadline_still_wins_when_it_ends_before_the_request_timeout() -> None:
    connection_closed = asyncio.Event()
    server, url = await _request_url(
        _trickling_handler(b"HTTP/1.1 200 OK\r\nX-Trickle: ", b"a", connection_closed)
    )
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await asyncio.wait_for(
                fetch_streaming_response(
                    Fetcher,
                    url,
                    {"timeout": 0.08, "stealthy_headers": False},
                    budget=_budget(duration=0.08),
                ),
                timeout=5,
            )
    finally:
        server.close()
        await server.wait_closed()

    assert exc_info.value.limit_name is BudgetLimitName.run_duration_seconds


async def test_cookie_jar_preserves_redirect_and_rfc_scope_without_conflicts() -> None:
    observed: list[tuple[str, str | None]] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            lines = request.decode("latin-1").split("\r\n")
            path = lines[0].split()[1]
            headers = {
                name.lower(): value.strip()
                for line in lines[1:]
                if ":" in line
                for name, value in [line.split(":", 1)]
            }
            observed.append((path, headers.get("cookie")))
            response_headers = b""
            if path == "/start":
                response_headers = (
                    b"Set-Cookie: gate=ok; Path=/\r\n"
                    b"Set-Cookie: session=root; Path=/\r\n"
                    b"Set-Cookie: session=area; Path=/area\r\n"
                    b"Set-Cookie: expired=gone; Max-Age=0; Path=/\r\n"
                    b"Set-Cookie: secure=secret; Secure; Path=/\r\n"
                    b"Set-Cookie: scoped=yes; Domain=origin.example; Path=/\r\n"
                )
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                + response_headers
                + b"Content-Length: 2\r\n\r\nok"
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, base_url = await _request_url(handler)
    connect_base = base_url.rstrip("/")
    jar = httpx.Cookies()
    kwargs = {"timeout": 2, "stealthy_headers": False, "cookie_jar": jar}
    try:
        first = await fetch_streaming_response(
            Fetcher,
            f"{connect_base}/start",
            {**kwargs, "cookie_url": "http://origin.example/start"},
            budget=None,
        )
        await fetch_streaming_response(
            Fetcher,
            f"{connect_base}/area/final",
            {**kwargs, "cookie_url": "http://origin.example/area/final"},
            budget=None,
        )
        await fetch_streaming_response(
            Fetcher,
            f"{connect_base}/other",
            {**kwargs, "cookie_url": "http://other.example/other"},
            budget=None,
        )
        await fetch_streaming_response(
            Fetcher,
            f"{connect_base}/subdomain",
            {**kwargs, "cookie_url": "http://sub.origin.example/subdomain"},
            budget=None,
        )
    finally:
        server.close()
        await server.wait_closed()

    assert first.cookies["session"] in {"root", "area"}
    same_origin = observed[1][1] or ""
    assert "gate=ok" in same_origin
    assert "session=root" in same_origin
    assert "session=area" in same_origin
    assert "expired=gone" not in same_origin
    assert "secure=secret" not in same_origin
    assert observed[2][1] is None
    assert observed[3][1] == "scoped=yes"


@pytest.mark.asyncio
async def test_unparseable_location_header_is_not_retried_and_classifies_as_http_error(
    monkeypatch,
    tmp_path,
) -> None:
    attempts = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal attempts
        attempts += 1
        try:
            await _read_request(reader)
            writer.write(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: http://[::1/\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, connect_url = await _request_url(handler)
    target = TargetConfig.model_validate(
        {"url": "http://origin.example/redirect", "selectors": {"title": "h1"}}
    )
    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda _url: ResolvedPublicURL(connect_url, "origin.example", "origin.example"),
    )
    try:
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=3, backoff_max=0),
            adaptive_dir=str(tmp_path),
        )
    finally:
        server.close()
        await server.wait_closed()

    assert attempts == 1
    assert result.status == "failed"
    assert result.error_type is ErrorType.http_error
    assert result.http_status is None
    assert result.error_detail is not None
    assert "Invalid URL in location header" in result.error_detail


@pytest.mark.asyncio
async def test_server_disconnect_before_response_retries_and_classifies_as_network_error(
    monkeypatch,
    tmp_path,
) -> None:
    attempts = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal attempts
        attempts += 1
        try:
            await _read_request(reader)
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, connect_url = await _request_url(handler)
    target = TargetConfig.model_validate(
        {"url": "http://origin.example/disconnect", "selectors": {"title": "h1"}}
    )
    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda _url: ResolvedPublicURL(connect_url, "origin.example", "origin.example"),
    )
    try:
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=3, backoff_max=0),
            adaptive_dir=str(tmp_path),
        )
    finally:
        server.close()
        await server.wait_closed()

    assert attempts == 3
    assert result.status == "failed"
    assert result.error_type is ErrorType.network_error
    assert result.http_status is None
