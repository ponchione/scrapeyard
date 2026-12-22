"""Bounded async transport for production basic HTTP fetches."""

from __future__ import annotations

import asyncio
import codecs
import math
import re
import ssl
from collections.abc import Iterator, Mapping
from functools import cache
from http.cookiejar import DefaultCookiePolicy
from typing import Any

import httpx
from scrapling import Fetcher
from scrapling.engines.toolbelt.custom import Response
from scrapling.engines.toolbelt.fingerprints import (
    generate_convincing_referer as generate_convincing_referer,
    generate_headers,
)
from tldextract import tldextract

from scrapeyard.common.async_tools import await_cleanup
from scrapeyard.common.budgets import RunBudget
from scrapeyard.common.run_threads import run_thread_work
from scrapeyard.common.traffic import OFFLINE_TLD_EXTRACTOR
from scrapeyard.engine.content_coding import content_decoder
from scrapeyard.engine.url_guard import canonical_url_origin

_STREAM_CHUNK_BYTES = 64 * 1024
# A page that names its encoding in a <meta> does so in its first KiB.
_META_CHARSET_RE = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_SURROGATE_FREE_CODECS = frozenset({"utf-8", "ascii", "iso8859-1", "cp1252"})
# Response attribute carrying the encoded body bytes received for the traffic report.
RECEIVED_BYTES_ATTRIBUTE = "_scrapeyard_received_bytes"

# Scrapling's referer and adaptive-storage helpers share this default extractor.
# Use the dependency's bundled snapshot, never an unbudgeted runtime download.
tldextract.TLD_EXTRACTOR = OFFLINE_TLD_EXTRACTOR


@cache
def _tls_context() -> ssl.SSLContext:
    """Return the verifying TLS context every basic transport shares.

    It is the context httpx builds for ``verify=True`` without environment
    overrides; loading its CA bundle for each client cost about 20 ms. All
    basic transports speak HTTP/1.1 only, so the ALPN list httpcore sets on it
    is always the same.
    """
    return httpx.create_ssl_context(trust_env=False)


class BasicSession:
    """One target's cookie jar and at most one origin/endpoint-specific pool."""

    def __init__(self) -> None:
        self.cookies = httpx.Cookies()
        self.cookies.jar.set_policy(
            DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrict)
        )
        self._client: httpx.AsyncClient | None = None
        self._key: tuple[Any, ...] | None = None

    async def client(self, url: str, logical_url: str, proxy: Any) -> httpx.AsyncClient:
        key = (canonical_url_origin(logical_url), canonical_url_origin(url), proxy)
        if self._client is None or key != self._key:
            if self._client is not None:
                old, self._client, self._key = self._client, None, None
                await old.aclose()
            self._client = httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(
                    verify=_tls_context(), proxy=proxy, retries=0, trust_env=False,
                ),
                trust_env=False,
            )
            self._key = key
        # Only the logical-URL jar may route cookies; the client's jar sees IPs.
        self._client.cookies.clear()
        return self._client

    async def aclose(self) -> None:
        client, self._client, self._key = self._client, None, None
        self.cookies.clear()
        if client is not None:
            await client.aclose()


def _request_headers(url: str, supplied: Mapping[str, str]) -> httpx.Headers:
    """Return a browser's headers for a top-level visit to *url* from a search."""
    headers = httpx.Headers(supplied)
    for name, value in generate_headers(browser_mode=False).items():
        headers[name] = value
    referer = generate_convincing_referer(url)
    if referer:
        headers["referer"] = referer
    # browserforge rotates these values among the names.
    headers["Sec-Fetch-Site"] = "cross-site" if referer else "none"
    headers["Sec-Fetch-Mode"] = "navigate"
    headers["Sec-Fetch-User"] = "?1"
    headers["Sec-Fetch-Dest"] = "document"
    return headers


def _declared_content_length(response: httpx.Response) -> int | None:
    if "transfer-encoding" in response.headers:
        return None
    values = response.headers.get_list("content-length")
    if len(values) != 1:
        return None
    token = values[0].strip()
    if not (token.isascii() and token.isdigit()):
        return None
    return int(token)


def _decode_body(body: bytes, encoding: str | None) -> str:
    """Decode *body* as declared, or as UTF-8 when that gives nothing parseable.

    Without an *encoding* from the response's headers, a body that is not UTF-8
    is decoded as its own <meta> declares.
    """
    if encoding is None:
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            declared = _META_CHARSET_RE.search(body, 0, 1024)
            encoding = "utf-8" if declared is None else declared[1].decode("ascii")
    try:
        codec = codecs.lookup(encoding)
        if codec.name == "punycode":
            # Its decoder is pure Python and quadratic: a 1.3 MB page that
            # declared it held the event loop for 34 s. No browser reads one.
            raise LookupError(encoding)
        text = body.decode(encoding, errors="replace")
    except (LookupError, UnicodeError):
        # Not a text encoding (zlib), or one that rejects replacement (idna).
        return body.decode("utf-8", errors="replace")
    # utf-7 and the unicode_escape codecs can decode to surrogate code points,
    # which no encoder accepts, so parsing the page would fail. Common codecs
    # never decode to surrogates and skip the scan.
    if codec.name not in _SURROGATE_FREE_CODECS and _SURROGATE_RE.search(text):
        return body.decode("utf-8", errors="replace")
    return text


def _parsed_response(body: bytes, encoding: str | None, response_kwargs: dict[str, Any]) -> Response:
    text = _decode_body(body, encoding)
    return Response(text=text, body=b"", encoding="", **response_kwargs)


async def fetch_streaming_response(
    session: BasicSession,
    url: str,
    call_kwargs: dict[str, Any],
    *,
    logical_url: str | None = None,
    budget: RunBudget | None,
) -> Response:
    """Stream one response and close it at the byte or monotonic run limit.

    *url* may name a pinned address: the headers and cookies are those of
    *logical_url*. ``timeout`` bounds each connect, write and read, and also the
    whole request through the last body byte, so a server that trickles bytes
    cannot hold the fetch until the run deadline.
    """

    logical_url = logical_url or url
    timeout = float(call_kwargs["timeout"])
    headers = _request_headers(logical_url, call_kwargs.get("headers") or {})
    # Match cookies against the logical URL, not a pinned IP.
    logical_request = httpx.Request("GET", logical_url)
    session.cookies.set_cookie_header(logical_request)
    if "cookie" in logical_request.headers:
        headers["Cookie"] = logical_request.headers["cookie"]

    async def _request() -> tuple[bytes, str | None, dict[str, Any], int]:
        client = await session.client(url, logical_url, call_kwargs.get("proxy"))
        async with client.stream(
            "GET",
            url,
            headers=headers,
            follow_redirects=False,
            timeout=timeout,
            extensions=call_kwargs.get("extensions"),
        ) as response:
            session.cookies.extract_cookies(httpx.Response(
                response.status_code, headers=response.headers, request=logical_request,
            ))
            if budget is not None:
                declared = _declared_content_length(response)
                if declared is not None:
                    await budget.check_fetched_capacity(declared)
            chunks: list[bytes] = []

            async def keep(pieces: Iterator[tuple[bytes, bool]]) -> None:
                # Each piece is bounded, so the budget stops a body that
                # inflates past it near its ceiling, and the request's
                # timeout can still end one inflating within it. What one
                # of stacked codings hands the next is charged as well.
                for piece, kept in pieces:
                    if budget is not None:
                        await budget.consume_fetched_bytes(len(piece))
                    if kept:
                        chunks.append(piece)
                    await asyncio.sleep(0)

            decoder = content_decoder(response.headers)
            async for chunk in response.aiter_raw(chunk_size=_STREAM_CHUNK_BYTES):
                await keep(decoder.decode(chunk))
            await keep(decoder.flush())
            return (
                b"".join(chunks),
                response.charset_encoding,
                {
                    "url": str(response.url),
                    "status": response.status_code,
                    "reason": response.reason_phrase,
                    "cookies": {},
                    "headers": dict(response.headers),
                    "request_headers": dict(response.request.headers),
                    **Fetcher._generate_parser_arguments(),
                    **(call_kwargs.get("custom_config") or {}),
                },
                response.num_bytes_downloaded,
            )

    run_remaining = math.inf
    if budget is not None:
        budget.check_deadline()
        run_remaining = budget.remaining_seconds
    task = asyncio.create_task(_request())
    try:
        done, _pending = await asyncio.wait({task}, timeout=min(timeout, run_remaining))
    finally:
        if not task.done():
            task.cancel()
            await await_cleanup(asyncio.gather(task, return_exceptions=True))
    if not done:
        # A request limit equal to the run's remaining time (the scraper caps it
        # there) still ends as the run's duration failure.
        if budget is not None and timeout >= run_remaining:
            budget.exhaust_duration()
        raise httpx.TimeoutException(
            f"Basic fetch did not finish within its {timeout:g} s total timeout"
        )
    body, encoding, response_kwargs, received = task.result()
    # Decoding and parsing take about 14 ms per MiB, so they run on the run's
    # threads: on the event loop a 20 MiB page held every other run, and the
    # API, for a third of a second. Outside the request's own timeout, which
    # ends at the last body byte: a page that has arrived is not refetched
    # because the threads were busy.
    result = await run_thread_work(
        _parsed_response, body, encoding, response_kwargs, run_budget=budget,
    )
    setattr(result, RECEIVED_BYTES_ATTRIBUTE, received)
    return result
