"""Bounded async transport for production basic HTTP fetches."""

from __future__ import annotations

import asyncio
import codecs
import re
import ssl
from collections.abc import Iterator, Mapping
from contextlib import AsyncExitStack
from functools import cache
from http.cookiejar import CookieJar, DefaultCookiePolicy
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


def _set_header_case_insensitive(
    headers: dict[str, str],
    name: str,
    value: str,
) -> None:
    """Set *name* to *value* while removing any case-variant duplicate keys."""
    target_lower = name.lower()
    existing = [key for key in headers if key.lower() == target_lower]
    if not existing or existing == [name]:
        headers[name] = value
        return
    updated: dict[str, str] = {}
    placed = False
    for key, current_value in headers.items():
        if key.lower() == target_lower:
            if not placed:
                updated[name] = value
                placed = True
        else:
            updated[key] = current_value
    headers.clear()
    headers.update(updated)


def _normalize_sec_fetch_headers(
    headers: dict[str, str],
    *,
    supplied_names: set[str],
) -> None:
    """Replace browserforge's rotated Sec-Fetch-* values unless caller-supplied."""
    has_referer = any(
        name.lower() == "referer" and bool(value.strip())
        for name, value in headers.items()
    )
    normalized = {
        "Sec-Fetch-Site": "cross-site" if has_referer else "none",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Dest": "document",
    }
    for name, value in normalized.items():
        if name.lower() not in supplied_names:
            _set_header_case_insensitive(headers, name, value)


def _request_headers(url: str, supplied: object, *, stealthy: bool) -> dict[str, str]:
    headers: dict[str, str] = {}
    if isinstance(supplied, Mapping):
        for name, value in supplied.items():
            _set_header_case_insensitive(headers, str(name), str(value))
    supplied_names = {name.lower() for name in headers}
    if stealthy:
        generated = generate_headers(browser_mode=False)
        generated_names: set[str] = set()
        for name, value in generated.items():
            key = str(name)
            lower_key = key.lower()
            if lower_key not in supplied_names and lower_key not in generated_names:
                headers[key] = str(value)
                generated_names.add(lower_key)
        if "referer" not in supplied_names:
            referer = generate_convincing_referer(url)
            if referer:
                headers["referer"] = str(referer)
        _normalize_sec_fetch_headers(headers, supplied_names=supplied_names)
    elif "user-agent" not in supplied_names:
        generated = generate_headers(browser_mode=False)
        user_agent = next(
            (value for name, value in generated.items() if str(name).lower() == "user-agent"),
            None,
        )
        if user_agent is not None:
            headers["User-Agent"] = str(user_agent)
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


def _has_strict_cookie_policy(cookie_jar: httpx.Cookies) -> bool:
    policy = getattr(cookie_jar.jar, "_policy", None)
    return (
        isinstance(policy, DefaultCookiePolicy)
        and (policy.strict_ns_domain & DefaultCookiePolicy.DomainStrict)
        == DefaultCookiePolicy.DomainStrict
    )


def _apply_cookie_jar(
    cookie_jar: httpx.Cookies,
    logical_url: str,
    headers: dict[str, str],
) -> httpx.Request:
    """Apply RFC cookie matching against the logical URL, not a pinned IP."""

    logical_request = httpx.Request("GET", logical_url)
    if not cookie_jar.jar or any(name.lower() == "cookie" for name in headers):
        return logical_request
    if _has_strict_cookie_policy(cookie_jar):
        target_jar = cookie_jar
    else:
        strict_jar = CookieJar(
            policy=DefaultCookiePolicy(
                strict_ns_domain=DefaultCookiePolicy.DomainStrict,
            )
        )
        for cookie in cookie_jar.jar:
            strict_jar.set_cookie(cookie)
        target_jar = httpx.Cookies(strict_jar)
    target_jar.set_cookie_header(logical_request)
    cookie_header = logical_request.headers.get("cookie")
    if cookie_header is not None:
        headers["Cookie"] = cookie_header
    return logical_request


def _response_cookie_metadata(cookies: httpx.Cookies) -> dict[str, str]:
    """Return non-throwing Scrapling metadata for a possibly duplicate jar.

    Cookie routing retains the full domain/path-aware jar.  Scrapling's
    name-only metadata mapping uses the last value in jar order when response
    cookies repeat a name at different paths or domains.  Valueless cookies
    remain in the routing jar and are represented as empty strings in metadata.
    """

    return {cookie.name: cookie.value or "" for cookie in cookies.jar}


async def fetch_streaming_response(
    fetcher_cls: Any,
    url: str,
    call_kwargs: dict[str, Any],
    *,
    budget: RunBudget | None,
) -> Any:
    """Stream one response and close it at the byte or monotonic run limit.

    ``timeout`` bounds each connect, write and read as before, and also the
    whole request through the last body byte, so a server that trickles bytes
    cannot hold the fetch until the run deadline.
    """

    kwargs = dict(call_kwargs)
    proxy = kwargs.pop("proxy", None)
    kwargs.pop("retries", None)
    timeout = kwargs.pop("timeout", 10)
    total_timeout = float(timeout) if isinstance(timeout, int | float) else None
    follow_redirects = bool(kwargs.pop("follow_redirects", False))
    stealthy = bool(kwargs.pop("stealthy_headers", True))
    custom_config = kwargs.pop("custom_config", None) or {}
    if not isinstance(custom_config, dict):
        raise ValueError("Custom parser config must be a mapping")
    extensions = kwargs.pop("extensions", None)
    header_url = str(kwargs.pop("header_url", url))
    headers = _request_headers(
        header_url,
        kwargs.pop("headers", None),
        stealthy=stealthy,
    )
    cookie_jar = kwargs.pop("cookie_jar", None)
    cookie_url = str(kwargs.pop("cookie_url", url))
    if cookie_jar is not None and not isinstance(cookie_jar, httpx.Cookies):
        raise TypeError("cookie_jar must be an httpx.Cookies instance")
    logical_request = (
        _apply_cookie_jar(cookie_jar, cookie_url, headers)
        if cookie_jar is not None
        else None
    )
    parser_arguments = {
        **(Fetcher if isinstance(fetcher_cls, BasicSession) else fetcher_cls)._generate_parser_arguments(),
        **custom_config,
    }

    async def _request() -> Any:
        async with AsyncExitStack() as stack:
            session = fetcher_cls if isinstance(fetcher_cls, BasicSession) else BasicSession()
            if session is not fetcher_cls:
                stack.push_async_callback(session.aclose)
            client = await session.client(url, header_url, proxy)
            response = await stack.enter_async_context(client.stream(
                "GET",
                url,
                headers=headers,
                follow_redirects=follow_redirects,
                timeout=timeout,
                extensions=extensions,
                **kwargs,
            ))
            logical_response: httpx.Response | None = None
            if cookie_jar is not None and logical_request is not None:
                logical_response = httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    request=logical_request,
                )
                cookie_jar.extract_cookies(logical_response)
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
            body = chunks[0] if len(chunks) == 1 else b"".join(chunks)
            chunks.clear()
            downloaded = (
                body,
                response.charset_encoding,
                {
                    "url": str(response.url),
                    "status": response.status_code,
                    "reason": response.reason_phrase,
                    "cookies": _response_cookie_metadata(
                        (logical_response if logical_response is not None else response).cookies
                    ),
                    "headers": dict(response.headers),
                    "request_headers": dict(response.request.headers),
                    "method": response.request.method,
                    "history": [],
                    **parser_arguments,
                },
                response.num_bytes_downloaded,
            )
            return downloaded

    async def _parse(downloaded: tuple[bytes, str | None, dict[str, Any], int]) -> Any:
        # Decoding and parsing take about 14 ms per MiB, so they run on the
        # run's threads: on the event loop a 20 MiB page held every other run,
        # and the API, for a third of a second. Outside the request's own
        # timeout, which ends at the last body byte: a page that has arrived
        # is not refetched because the threads were busy.
        body_bytes, encoding, response_kwargs, received = downloaded
        result = await run_thread_work(
            _parsed_response, body_bytes, encoding, response_kwargs, run_budget=budget,
        )
        setattr(result, RECEIVED_BYTES_ATTRIBUTE, received)
        return result

    if budget is None and total_timeout is None:
        return await _parse(await _request())
    task: asyncio.Task[Any] | None = None
    run_remaining: float | None = None
    try:
        if budget is not None:
            budget.check_deadline()
            run_remaining = budget.remaining_seconds
        # A request limit equal to the run's remaining time (the scraper caps it
        # there) still ends as the run's duration failure.
        request_limit_first = total_timeout is not None and (
            run_remaining is None or total_timeout < run_remaining
        )
        task = asyncio.create_task(_request())
        done, _pending = await asyncio.wait(
            {task},
            timeout=total_timeout if request_limit_first else run_remaining,
        )
    except BaseException:
        if task is not None and not task.done():
            task.cancel()
            await await_cleanup(asyncio.gather(task, return_exceptions=True))
        raise
    assert task is not None
    if task in done:
        return await _parse(task.result())
    task.cancel()
    await await_cleanup(asyncio.gather(task, return_exceptions=True))
    if not request_limit_first:
        assert budget is not None
        budget.exhaust_duration()
    raise httpx.TimeoutException(
        f"Basic fetch did not finish within its {total_timeout:g} s total timeout"
    )
