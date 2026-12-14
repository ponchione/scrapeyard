"""Regression tests for engine fetch, browser session/pool/debug, cache, guard, and proxy fixes."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import zstandard
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from scrapling import Fetcher, PlayWrightFetcher

from scrapeyard.config.schema import BrowserConfig, FetcherType, PageCacheMode, TargetConfig
from scrapeyard.engine import (
    asset_cache,
    basic_fetch,
    browser_debug,
    browser_session,
    content_coding,
    page_cache,
    rate_limiter,
    url_guard,
)
from scrapeyard.engine.asset_cache import AssetCache, freshness_seconds
from scrapeyard.engine.basic_fetch import BasicSession, fetch_streaming_response
from scrapeyard.engine.browser_debug import (
    BrowserPageActionError,
    BrowserTransportTimeout,
    capture_browser_state,
    default_debug_blob,
    fetch_browser_response,
)
from scrapeyard.engine.browser_pool import BrowserPool
from scrapeyard.engine.browser_session import BrowserSession
from scrapeyard.engine.content_coding import MAX_CONTENT_CODINGS, content_decoder
from scrapeyard.engine.domain_guard import normalize_guard_host
from scrapeyard.engine.fetch_classifier import classify_page_signals, classify_rendered_outcome
from scrapeyard.engine.page_cache import PageCache
from scrapeyard.engine.proxy import redact_proxy_url, resolve_proxy
from scrapeyard.engine.rate_limiter import LocalDomainRateLimiter, RedisDomainRateLimiter
from scrapeyard.engine.scrape_models import ClickPaginationSpec
from scrapeyard.engine.subrequest_filter import SubrequestFilter
from scrapeyard.engine.url_guard import (
    UnsafeURLError,
    URLResolutionError,
    activate_deployment_secret_redaction,
    canonical_url_origin,
    redact_sensitive_config_text,
    redact_sensitive_mapping,
    reset_deployment_secret_redaction,
    resolve_public_url,
    url_host_label,
)
from scrapeyard.models.job import ErrorType
from tests.factories import make_budget, make_target_config

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _start_server(handler: Any) -> tuple[asyncio.AbstractServer, str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/"


def _make_mock_browser_page(
    *,
    url: str = "https://example.com/",
    content_type: str = "text/html; charset=utf-8",
    html: str = "<html><body><h1>ok</h1></body></html>",
    goto_returns_none: bool = False,
) -> tuple[MagicMock, MagicMock, dict[str, list[Any]]]:
    page_listeners: dict[str, list[Any]] = {}

    def page_on(event: str, handler: Any) -> None:
        page_listeners.setdefault(event, []).append(handler)

    def page_remove(event: str, handler: Any) -> None:
        if event in page_listeners and handler in page_listeners[event]:
            page_listeners[event].remove(handler)

    nav_response = MagicMock(
        status=200,
        status_text="OK",
        headers={"content-type": content_type},
        all_headers=AsyncMock(return_value={"content-type": content_type}),
        request=MagicMock(
            resource_type="document",
            is_navigation_request=MagicMock(return_value=True),
            all_headers=AsyncMock(return_value={}),
            redirected_from=None,
        ),
    )

    page = MagicMock(frames=[])
    page.url = url
    page.is_closed.return_value = False
    page.close = AsyncMock()
    page.on = MagicMock(side_effect=page_on)
    page.remove_listener = MagicMock(side_effect=page_remove)
    page.wait_for_load_state = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.content = AsyncMock(return_value=html)
    page.title = AsyncMock(return_value="Title")
    page.evaluate = AsyncMock(return_value=html)

    async def goto(_url: str, **_kwargs: Any) -> Any:
        for handler in list(page_listeners.get("response", [])):
            handler(nav_response)
        return None if goto_returns_none else nav_response

    page.goto = AsyncMock(side_effect=goto)

    browser = MagicMock()
    browser.is_connected.return_value = True
    context = MagicMock(browser=browser, pages=[page])
    context.route = AsyncMock()
    context.unroute = AsyncMock()
    context.set_offline = AsyncMock()
    context.new_page = AsyncMock(return_value=page)
    context.cookies = AsyncMock(return_value=[])
    return context, page, page_listeners


# ---------------------------------------------------------------------------
# BUG-1 + PERF-1: encoding handling in browser_session & basic_fetch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        "text/html; charset=punycode",
        "text/html; charset=utf-8-sig",
        "text/html",
    ],
)
async def test_browser_session_ignores_exotic_charset_for_parsed_response(
    content_type: str,
) -> None:
    context, _page, _listeners = _make_mock_browser_page(
        content_type=content_type,
        html="<html><body><h1>caf\u00e9 \u2603</h1></body></html>",
    )
    session = BrowserSession(PlayWrightFetcher)
    session._context = context

    response = await session.fetch("https://example.com/", {"wait": 0}, AsyncMock())

    assert response.encoding == "utf-8"
    assert response.headers["content-type"] == content_type
    assert response.css_first("h1::text") == "caf\u00e9 \u2603"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charset", "raw_body", "expected_text"),
    [
        ("utf-8", b"<html><body><h1>plain</h1></body></html>", "plain"),
        ("utf-8-sig", b"\xef\xbb\xbf<html><body><h1>bom \xc3\xa9</h1></body></html>", "bom \u00e9"),
        ("iso-8859-1", b"<html><body><h1>caf\xe9</h1></body></html>", "caf\u00e9"),
    ],
)
async def test_basic_fetch_always_parses_decoded_text_as_utf8(
    charset: str,
    raw_body: bytes,
    expected_text: str,
) -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                + f"Content-Type: text/html; charset={charset}\r\n".encode()
                + f"Content-Length: {len(raw_body)}\r\nConnection: close\r\n\r\n".encode()
                + raw_body
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, url = await _start_server(handler)
    try:
        response = await fetch_streaming_response(
            Fetcher, url, {"timeout": 5, "stealthy_headers": False}, budget=None,
        )
    finally:
        server.close()
        await server.wait_closed()

    assert response.encoding == "utf-8"
    assert response.css_first("h1::text") == expected_text


# ---------------------------------------------------------------------------
# PERF-5 + BUG-11 + BUG-13: basic_fetch lazy headers, cookies, client reset, cleanup
# ---------------------------------------------------------------------------


def test_basic_fetch_request_headers_skips_fingerprint_generation_when_unneeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def spy_generate_headers(*, browser_mode: bool = False) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"User-Agent": "SpyUA"}

    monkeypatch.setattr(basic_fetch, "generate_headers", spy_generate_headers)

    headers = basic_fetch._request_headers(
        "https://example.com/", {"User-Agent": "CustomUA"}, stealthy=False,
    )
    assert headers == {"User-Agent": "CustomUA"}
    assert calls == 0

    headers_no_ua = basic_fetch._request_headers("https://example.com/", {}, stealthy=False)
    assert headers_no_ua["User-Agent"] == "SpyUA"
    assert calls == 1


def test_basic_fetch_apply_cookie_jar_skips_strict_jar_when_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_cookie_jar(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("CookieJar should not be allocated when cookie_jar is empty")

    monkeypatch.setattr(basic_fetch, "CookieJar", fail_cookie_jar)
    headers: dict[str, str] = {}
    basic_fetch._apply_cookie_jar(httpx.Cookies(), "https://example.com/", headers)
    assert "Cookie" not in headers


@pytest.mark.asyncio
async def test_basic_fetch_retains_ip_pinned_domain_cookie_in_metadata() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Set-Cookie: sid=pinned-ok; Domain=origin.example; Path=/\r\n"
                b"Content-Length: 2\r\nConnection: close\r\n\r\nok"
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    server, ip_url = await _start_server(handler)
    jar = httpx.Cookies()
    try:
        response = await fetch_streaming_response(
            Fetcher,
            ip_url,
            {
                "timeout": 5,
                "stealthy_headers": False,
                "cookie_jar": jar,
                "cookie_url": "http://origin.example/",
                "header_url": "http://origin.example/",
                "headers": {"Host": "origin.example"},
            },
            budget=None,
        )
    finally:
        server.close()
        await server.wait_closed()

    assert response.cookies == {"sid": "pinned-ok"}
    assert jar.get("sid", domain=".origin.example") == "pinned-ok"


@pytest.mark.asyncio
async def test_basic_session_client_clears_state_before_closing_previous_client() -> None:
    session = BasicSession()
    first = await session.client("http://127.0.0.1:8001/", "http://a.example/", None)

    async def failing_close() -> None:
        raise RuntimeError("close failed")

    first.aclose = failing_close  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="close failed"):
        await session.client("http://127.0.0.1:8002/", "http://b.example/", None)

    # Previous state was cleared before aclose(), so asking for the original origin
    # constructs a brand new client instead of returning the failed/closing one.
    fresh = await session.client("http://127.0.0.1:8001/", "http://a.example/", None)
    try:
        assert fresh is not first
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_basic_fetch_and_browser_session_ignore_non_ascii_content_length() -> None:
    resp = httpx.Response(200, headers=httpx.Headers([(b"content-length", b"\xb2")]))
    assert basic_fetch._declared_content_length(resp) is None

    fake_pw_resp = SimpleNamespace(
        status=200,
        headers={"content-length": "\u00b2"},
        request=SimpleNamespace(method="GET"),
    )
    assert browser_session._declared_response_bytes(fake_pw_resp) is None


# ---------------------------------------------------------------------------
# BUG-4, BUG-5, BUG-6, BUG-7, BUG-8: browser_session fixes
# ---------------------------------------------------------------------------


class _ClickNavPage:
    """Minimal page fake whose URL changes on click."""

    def __init__(self, urls: list[str], items: list[str]) -> None:
        self._urls = urls
        self._items = items
        self.index = 0
        self.snapshots = 0

    @property
    def url(self) -> str:
        return self._urls[self.index]

    def on(self, _event: str, _handler: Any) -> None:
        return None

    def remove_listener(self, _event: str, _handler: Any) -> None:
        return None

    def locator(self, _query: str) -> Any:
        page = self

        class _Loc:
            first = None

            def __init__(self) -> None:
                self.first = self

            async def count(self) -> int:
                return 0 if page.index >= len(page._urls) - 1 else 1

            async def is_visible(self) -> bool:
                return True

            async def is_enabled(self) -> bool:
                return True

            async def get_attribute(self, _name: str) -> None:
                return None

            async def click(self, **_kwargs: Any) -> None:
                page.index += 1

        return _Loc()

    async def evaluate(self, _script: str, _arg: Any) -> dict[str, Any]:
        return {"count": 1, "hash": self._items[self.index]}

    async def wait_for_function(self, _script: str, **_kwargs: Any) -> Any:
        item = self._items[self.index]

        class _Handle:
            async def json_value(self) -> dict[str, Any]:
                return {"count": 1, "hash": item}

            async def dispose(self) -> None:
                return None

        return _Handle()

    async def wait_for_load_state(self, _state: str) -> None:
        return None

    async def wait_for_timeout(self, _ms: float) -> None:
        return None

    async def content(self) -> str:
        self.snapshots += 1
        return f"<html><body><li class='card'>{self._items[self.index]}</li></body></html>"


@pytest.mark.asyncio
async def test_click_pagination_refuses_unsafe_post_click_destination() -> None:
    page = _ClickNavPage(
        ["https://example.com/page1", "http://127.0.0.1/private"],
        ["p1", "p2"],
    )
    context = MagicMock()
    context.cookies = AsyncMock(return_value=[])
    engine = MagicMock(timeout=300, wait_selector=None, wait=0, adaptor_arguments={})
    resp = MagicMock(
        status=200,
        status_text="OK",
        headers={"content-type": "text/html"},
        all_headers=AsyncMock(return_value={}),
        request=MagicMock(all_headers=AsyncMock(return_value={})),
    )
    spec = ClickPaginationSpec("button.next", "css", "li.card", "css", max_pages=3)

    with pytest.raises(UnsafeURLError, match="non-public"):
        await BrowserSession(MagicMock())._click_through_pages(
            page, context, engine, resp, resp, None, spec,
        )

    assert page.snapshots == 0


@pytest.mark.asyncio
async def test_click_pagination_respects_page_one_dns_requirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_dns(*_args: Any, **_kwargs: Any) -> Any:
        raise socket.gaierror

    monkeypatch.setattr("scrapeyard.engine.url_guard.socket.getaddrinfo", fail_dns)
    page = _ClickNavPage(
        ["https://example.com/page1", "https://unresolved.example/page2"],
        ["p1", "p2"],
    )
    context = MagicMock()
    context.cookies = AsyncMock(return_value=[])
    engine = MagicMock(timeout=300, wait_selector=None, wait=0, adaptor_arguments={})
    resp = MagicMock(
        status=200,
        status_text="OK",
        headers={"content-type": "text/html"},
        all_headers=AsyncMock(return_value={}),
        request=MagicMock(all_headers=AsyncMock(return_value={})),
    )
    spec = ClickPaginationSpec("button.next", "css", "li.card", "css", max_pages=3)

    with pytest.raises(URLResolutionError, match="could not be resolved"):
        await BrowserSession(MagicMock())._click_through_pages(
            page, context, engine, resp, resp, None, spec, allow_unresolved_dns=False,
        )
    assert page.snapshots == 0


@pytest.mark.asyncio
async def test_browser_teardown_propagates_cancellation_even_after_fetch_error() -> None:
    teardown_entered = asyncio.Event()
    release_close = asyncio.Event()
    browser = MagicMock()
    browser.is_connected.return_value = True
    page = MagicMock(frames=[])
    page.is_closed.return_value = False
    page.close = AsyncMock()
    context = MagicMock(browser=browser, pages=[page])
    context.route = AsyncMock()
    context.unroute = AsyncMock()
    context.new_page = AsyncMock(return_value=page)

    async def set_offline(value: bool) -> None:
        if value:
            teardown_entered.set()
            await asyncio.Event().wait()

    context.set_offline = AsyncMock(side_effect=set_offline)
    page.goto = AsyncMock(side_effect=RuntimeError("original fetch failure"))

    session = BrowserSession(PlayWrightFetcher)
    session._context = context
    aclose_done = False

    async def stop_driver() -> None:
        nonlocal aclose_done
        await release_close.wait()
        aclose_done = True

    session._stack.push_async_callback(stop_driver)

    task = asyncio.create_task(session.fetch("https://example.com/", {}, AsyncMock()))
    await asyncio.wait_for(teardown_entered.wait(), timeout=2)
    task.cancel()
    await asyncio.sleep(0)
    release_close.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert aclose_done is True


@pytest.mark.asyncio
async def test_settle_after_click_disposes_observer_even_when_disconnect_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_session, "_CLICK_SETTLE_QUIET_MS", 20)
    monkeypatch.setattr(browser_session, "_CLICK_CHANGE_POLL_MS", 5)
    disposed = False

    class _Handle:
        async def evaluate(self, script: str) -> int:
            raise RuntimeError("context destroyed")

        async def dispose(self) -> None:
            nonlocal disposed
            disposed = True

    class _Page:
        async def evaluate_handle(self, _script: str) -> _Handle:
            return _Handle()

        async def wait_for_timeout(self, _ms: float) -> None:
            return None

    await BrowserSession._settle_after_click(_Page(), 50, set())
    assert disposed is True


@pytest.mark.asyncio
async def test_route_guard_suppresses_teardown_errors_after_route_failure() -> None:
    context, page, _listeners = _make_mock_browser_page()
    context.set_offline = AsyncMock(side_effect=[None, RuntimeError("context already gone"), None])
    page.close = AsyncMock(side_effect=RuntimeError("page already closed"))
    session = BrowserSession(PlayWrightFetcher)
    session._context = context

    route = MagicMock(
        request=SimpleNamespace(url="https://example.com/script.js"),
        abort=AsyncMock(),
    )

    async def failing_handler(_route: Any) -> None:
        raise RuntimeError("route exploded")

    async def goto(_url: str, **_kwargs: Any) -> Any:
        guard = context.route.call_args.args[1]
        # Must not raise from set_offline / close_page_once failure inside guard.
        await guard(route)
        raise RuntimeError("navigation aborted")

    page.goto = AsyncMock(side_effect=goto)

    with pytest.raises(RuntimeError, match="route exploded"):
        await session.fetch("https://example.com/", {}, failing_handler)
    route.abort.assert_awaited_once()


@pytest.mark.asyncio
async def test_navigate_and_settle_falls_back_to_final_response_when_goto_returns_none() -> None:
    context, _page, _listeners = _make_mock_browser_page(goto_returns_none=True)
    session = BrowserSession(PlayWrightFetcher)
    session._context = context

    response = await session.fetch("https://example.com/", {"wait": 0}, AsyncMock())
    assert response.status == 200
    assert response.css_first("h1::text") == "ok"


# ---------------------------------------------------------------------------
# BUG-2, BUG-3, ACC-4, ACC-8, PERF-2: browser_debug fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_failure_capture_handles_playwright_string_failure_property() -> None:
    target = make_target_config("https://example.com", fetcher=FetcherType.dynamic)
    capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    page = MagicMock()
    page.url = target.url
    page.title = AsyncMock(return_value="Ok")
    page.evaluate = AsyncMock(return_value="<html>ok</html>")
    handlers: dict[str, Any] = {}
    page.on.side_effect = lambda event, fn: handlers.__setitem__(event, fn)

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=None,
        capture=capture,
    )

    # Real Playwright Request exposes `.failure` as a `@property -> str | None`.
    req_with_str = SimpleNamespace(
        url="https://user:pass@cdn.example.com/a.js?token=secret",
        method="GET",
        resource_type="script",
        failure="net::ERR_ABORTED https://user:pass@cdn.example.com/a.js?k=v",
    )
    req_with_none = SimpleNamespace(
        url="https://cdn.example.com/b.js",
        method="GET",
        resource_type="script",
        failure=None,
    )
    handlers["requestfailed"](req_with_str)
    handlers["requestfailed"](req_with_none)

    assert capture["request_failures"][0] == {
        "url": "https://cdn.example.com/a.js?token=<redacted>",
        "method": "GET",
        "resource_type": "script",
        "error_text": "net::ERR_ABORTED https://cdn.example.com/a.js?k=<redacted>",
    }
    assert capture["request_failures"][1]["error_text"] == ""


@pytest.mark.asyncio
async def test_fetch_browser_response_attaches_listeners_before_goto_without_duplicates() -> None:
    context, page, listeners = _make_mock_browser_page()
    console_event = SimpleNamespace(type="error", text="early console error")
    failed_req = SimpleNamespace(
        url="https://cdn.example.com/early.js",
        method="GET",
        resource_type="script",
        failure="net::ERR_FAILED",
    )
    original_goto = page.goto.side_effect

    async def goto_emitting_events(url: str, **kwargs: Any) -> Any:
        # Listeners MUST already be attached before page.goto runs.
        assert len(listeners.get("console", [])) == 1
        assert len(listeners.get("requestfailed", [])) == 1
        listeners["console"][0](console_event)
        listeners["requestfailed"][0](failed_req)
        return await original_goto(url, **kwargs)

    page.goto = AsyncMock(side_effect=goto_emitting_events)
    session = BrowserSession(PlayWrightFetcher)
    session._context = context
    target = make_target_config("https://example.com/", fetcher=FetcherType.dynamic)

    _response, capture = await fetch_browser_response(
        session, target.url, target, FetcherType.dynamic, {"wait": 0}, None,
    )

    # No duplicate listeners registered after capture_browser_state ran.
    assert len(listeners["console"]) == 1
    assert len(listeners["requestfailed"]) == 1
    assert capture["console_messages"] == [{"type": "error", "text": "early console error"}]
    assert capture["request_failures"][0]["error_text"] == "net::ERR_FAILED"


@pytest.mark.asyncio
async def test_fetch_browser_response_strips_internal_keys_and_attaches_unsafe_url_debug() -> None:
    context, page, _listeners = _make_mock_browser_page(url="http://127.0.0.1/private")
    session = BrowserSession(PlayWrightFetcher)
    session._context = context
    target = make_target_config("https://example.com/", fetcher=FetcherType.dynamic)

    with pytest.raises(UnsafeURLError) as unsafe_exc:
        await fetch_browser_response(
            session, target.url, target, FetcherType.dynamic, {"wait": 0}, None,
        )

    debug = getattr(unsafe_exc.value, "debug", None)
    assert isinstance(debug, dict)
    assert debug["final_url"] == "http://127.0.0.1/private"
    assert "_page_action_exception" not in debug
    assert "_html_excerpt_captured" not in debug
    json.dumps(debug)

    # Required action failure propagated directly must also strip internal keys.
    context2, page2, _listeners2 = _make_mock_browser_page()
    page2.locator.return_value.click = AsyncMock(side_effect=RuntimeError("boom"))
    session2 = BrowserSession(PlayWrightFetcher)
    session2._context = context2
    action_target = TargetConfig(
        url="https://example.com/",
        fetcher=FetcherType.dynamic,
        selectors={"title": "h1"},
        browser={"actions": [{"type": "click", "selector": "#missing"}]},
    )

    with pytest.raises(BrowserPageActionError) as action_exc:
        await fetch_browser_response(
            session2, action_target.url, action_target, FetcherType.dynamic, {"wait": 0}, None,
        )

    assert "_page_action_exception" not in action_exc.value.debug
    assert "_html_excerpt_captured" not in action_exc.value.debug
    json.dumps(action_exc.value.debug)

    # Timeout after page_action must also strip internal keys from timeout_debug.
    context3, page3, _listeners3 = _make_mock_browser_page()
    page3.wait_for_timeout = AsyncMock(side_effect=PlaywrightTimeoutError("wait timed out"))
    session3 = BrowserSession(PlayWrightFetcher)
    session3._context = context3

    with pytest.raises(BrowserTransportTimeout) as timeout_exc:
        await fetch_browser_response(
            session3, target.url, target, FetcherType.dynamic, {"wait": 100}, None,
        )

    assert "_page_action_exception" not in timeout_exc.value.debug
    assert "_html_excerpt_captured" not in timeout_exc.value.debug
    json.dumps(timeout_exc.value.debug)


@pytest.mark.asyncio
async def test_route_guard_fails_closed_when_target_origin_is_none_and_skips_origin_without_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continued_headers: list[dict[str, str] | None] = []
    route = SimpleNamespace(
        request=SimpleNamespace(
            url="https://8.8.8.8/resource",
            resource_type="script",
            headers={"Accept": "*/*", "Authorization": "Bearer secret"},
            is_navigation_request=lambda: False,
            frame=SimpleNamespace(parent_frame=None),
        ),
        abort=AsyncMock(),
        continue_=AsyncMock(side_effect=lambda **kw: continued_headers.append(kw.get("headers"))),
    )

    # Case 1: scoped headers active, target_origin is None -> fail closed (strip headers).
    t_res = browser_debug._BROWSER_BLOCK_RESOURCES.set(False)
    t_org = browser_debug._BROWSER_TARGET_ORIGIN.set(None)
    t_hdr = browser_debug._BROWSER_ORIGIN_SCOPED_HEADERS.set(frozenset({"authorization"}))
    try:
        await browser_debug._guarded_async_intercept_route(route)
    finally:
        browser_debug._BROWSER_ORIGIN_SCOPED_HEADERS.reset(t_hdr)
        browser_debug._BROWSER_TARGET_ORIGIN.reset(t_org)
        browser_debug._BROWSER_BLOCK_RESOURCES.reset(t_res)

    assert continued_headers == [{"Accept": "*/*"}]

    # Case 2: no scoped headers -> canonical_url_origin is not called at all.
    def fail_origin(_url: str) -> Any:
        raise AssertionError("canonical_url_origin should not be called without scoped headers")

    monkeypatch.setattr(browser_debug, "canonical_url_origin", fail_origin)
    t_res2 = browser_debug._BROWSER_BLOCK_RESOURCES.set(False)
    t_hdr2 = browser_debug._BROWSER_ORIGIN_SCOPED_HEADERS.set(frozenset())
    try:
        await browser_debug._guarded_async_intercept_route(route)
    finally:
        browser_debug._BROWSER_ORIGIN_SCOPED_HEADERS.reset(t_hdr2)
        browser_debug._BROWSER_BLOCK_RESOURCES.reset(t_res2)


# ---------------------------------------------------------------------------
# BUG-9: browser_pool fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_browser_pool_pops_disconnected_before_close_and_drops_session_on_eviction_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_a = make_target_config("https://a.example.test/1", fetcher=FetcherType.dynamic)
    target_b = make_target_config("https://other-site.test/1", fetcher=FetcherType.dynamic)

    close_started = asyncio.Event()
    allow_close = asyncio.Event()
    sessions_seen_during_close: list[int] = []
    pool = BrowserPool(1)

    async def slow_aclose(self: BrowserSession) -> None:
        sessions_seen_during_close.append(pool.sessions)
        close_started.set()
        await allow_close.wait()

    monkeypatch.setattr(BrowserSession, "aclose", slow_aclose)
    session = await pool.acquire(target_a, None, PlayWrightFetcher)
    await pool.release(session)
    session._context = SimpleNamespace(browser=SimpleNamespace(is_connected=lambda: False))

    acquire_task = asyncio.create_task(pool.acquire(target_a, None, PlayWrightFetcher))
    await asyncio.wait_for(close_started.wait(), timeout=2)
    # Disconnected session was already popped from _groups before awaiting aclose().
    assert sessions_seen_during_close == [0]
    allow_close.set()
    fresh = await acquire_task
    await pool.release(fresh)

    # Now make eviction fail: the newly created unopened session must NOT leak into _idle.
    async def failing_aclose(self: BrowserSession) -> None:
        raise RuntimeError("evict boom")

    monkeypatch.setattr(BrowserSession, "aclose", failing_aclose)
    with pytest.raises(RuntimeError, match="evict boom"):
        await pool.acquire(target_b, None, PlayWrightFetcher)
    assert pool.sessions == 0
    assert pool._idle == {}


# ---------------------------------------------------------------------------
# BUG-10 + ACC-6: rate_limiter fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_rate_limiter_first_request_does_not_sleep_at_low_monotonic_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: 0.5)
    slept: list[float] = []

    async def record_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(rate_limiter.asyncio, "sleep", record_sleep)
    limiter = LocalDomainRateLimiter()

    await limiter.acquire("fresh.example", 10.0)
    assert slept == []


@pytest.mark.asyncio
async def test_local_rate_limiter_cancellation_wakes_saturated_waiters_and_prunes_ghosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    sleep_started = asyncio.Event()
    real_sleep = asyncio.sleep

    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: now)

    async def blocking_sleep(_delay: float) -> None:
        sleep_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(rate_limiter.asyncio, "sleep", blocking_sleep)

    limiter = LocalDomainRateLimiter(retention_seconds=1.0, max_domains=1)
    await limiter.acquire("a.example", 1.0)

    # Holder sleeps, waiter queues on same domain, newcomer waits on saturated capacity.
    holder = asyncio.create_task(limiter.acquire("a.example", 1.0))
    await asyncio.wait_for(sleep_started.wait(), timeout=2)
    waiter = asyncio.create_task(limiter.acquire("a.example", 1.0))
    await real_sleep(0)
    newcomer = asyncio.create_task(limiter.acquire("b.example", 1.0))
    await real_sleep(0)

    # Cancel both waiter and holder; newcomer MUST wake up and acquire without stranding.
    waiter.cancel()
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    with pytest.raises(asyncio.CancelledError):
        await holder

    await asyncio.wait_for(newcomer, timeout=2)
    assert set(limiter._locks) == {"b.example"}

    # Ghost key (in _locks without _last_request) is evicted before real keys and pruned on expiry.
    limiter2 = LocalDomainRateLimiter(retention_seconds=1.0, max_domains=2)
    limiter2._locks["ghost.example"] = asyncio.Lock()
    limiter2._domain_users["ghost.example"] = 0
    await limiter2.acquire("real.example", 1.0)
    await limiter2.acquire("third.example", 1.0)
    assert "ghost.example" not in limiter2._locks
    assert set(limiter2._locks) == {"real.example", "third.example"}

    # Pruning also removes ghost keys when retention window elapses.
    limiter3 = LocalDomainRateLimiter(retention_seconds=1.0, max_domains=5)
    limiter3._locks["ghost.example"] = asyncio.Lock()
    limiter3._domain_users["ghost.example"] = 0
    now = 105.0
    await limiter3.acquire("fresh.example", 1.0)
    assert "ghost.example" not in limiter3._locks


def test_redis_rate_limiter_lua_script_preserves_microsecond_precision() -> None:
    script = RedisDomainRateLimiter._LUA_ACQUIRE
    assert "tostring(now)" not in script
    assert "1000000" in script
    assert "%s.%06d" in script


# ---------------------------------------------------------------------------
# BUG-11: asset_cache fixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"cache-control": 'private = "Set-Cookie", max-age=600'}, None),
        ({"cache-control": "no-store = 1, max-age=600"}, None),
        ({"cache-control": 'no-cache = "Set-Cookie", max-age=600'}, None),
        ({"cache-control": "max-age = 600", "age": " 100 "}, 500),
        ({"cache-control": "max-age=\u00b2"}, None),
        ({"cache-control": "max-age=600", "age": "\u00b2"}, 600),
    ],
)
def test_asset_cache_freshness_handles_spaced_directives_and_non_ascii_digits(
    headers: dict[str, str],
    expected: float | None,
) -> None:
    assert freshness_seconds(headers) == expected


@pytest.mark.asyncio
async def test_asset_cache_wants_allows_refreshing_expired_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(asset_cache.time, "monotonic", lambda: now[0])
    cache = AssetCache()
    req = SimpleNamespace(url="https://example.test/app.js", method="GET", resource_type="script")

    async def all_headers() -> dict[str, str]:
        return {"cache-control": "public, max-age=10", "content-length": "\u00b2"}

    async def read_body() -> bytes:
        return b"v1"

    resp = SimpleNamespace(status=200, request=req, all_headers=all_headers, body=read_body)
    await cache.store("example.test", resp)
    assert cache.wants("example.test", resp) is False

    now[0] += 11.0
    assert cache.wants("example.test", resp) is True


# ---------------------------------------------------------------------------
# BUG-12: content_coding fixes
# ---------------------------------------------------------------------------


def test_zstd_decoder_empty_chunk_and_multiframe_streaming() -> None:
    headers = httpx.Headers({"content-encoding": "zstd"})
    empty_dec = content_decoder(headers)
    assert list(empty_dec.decode(b"")) == []
    assert list(empty_dec.flush()) == []

    # Two small zstd frames fitting inside one 64-byte slice yield separately.
    frame1 = zstandard.ZstdCompressor().compress(b"frame-one")
    frame2 = zstandard.ZstdCompressor().compress(b"frame-two")
    combined = frame1 + frame2
    assert len(combined) <= 64

    dec = content_decoder(headers)
    pieces = [piece for piece, kept in dec.decode(combined) if kept]
    pieces.extend(piece for piece, kept in dec.flush() if kept)
    assert pieces == [b"frame-one", b"frame-two"]


def test_a9_zstd_decoder_handles_exact_slice_and_chunk_frame_boundaries() -> None:
    headers = httpx.Headers({"content-encoding": "zstd"})
    compressor = zstandard.ZstdCompressor()

    # 1. Frame boundary across separate decode() chunks (frame1 ends cleanly at chunk EOF).
    frame1 = compressor.compress(b"chunk-one")
    frame2 = compressor.compress(b"chunk-two")
    dec_chunks = content_decoder(headers)
    pieces_chunks = [piece for piece, kept in dec_chunks.decode(frame1) if kept]
    pieces_chunks.extend(piece for piece, kept in dec_chunks.decode(frame2) if kept)
    pieces_chunks.extend(piece for piece, kept in dec_chunks.flush() if kept)
    assert pieces_chunks == [b"chunk-one", b"chunk-two"]

    # 2. Frame 1 ends at an exact 64-byte slice boundary inside a single decode() call.
    payload1 = bytes((i * 31 + 7) % 251 for i in range(55))
    exact_slice_frame1 = compressor.compress(payload1)
    assert len(exact_slice_frame1) == 64
    payload2 = b"second-frame-after-64-byte-boundary"
    exact_slice_frame2 = compressor.compress(payload2)

    dec_slice = content_decoder(headers)
    pieces_slice = [
        piece for piece, kept in dec_slice.decode(exact_slice_frame1 + exact_slice_frame2) if kept
    ]
    pieces_slice.extend(piece for piece, kept in dec_slice.flush() if kept)
    assert b"".join(pieces_slice) == payload1 + payload2

    # 3. Truncated second frame after a complete first frame still fails on flush().
    dec_trunc = content_decoder(headers)
    list(dec_trunc.decode(frame1))
    list(dec_trunc.decode(frame2[:-4]))
    with pytest.raises(httpx.DecodingError, match="incomplete"):
        list(dec_trunc.flush())


def test_content_decoder_checks_limit_before_constructing_decoders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed = 0

    def counting_factory() -> Any:
        nonlocal constructed
        constructed += 1
        raise AssertionError("should not construct decoders past MAX_CONTENT_CODINGS")

    monkeypatch.setitem(content_coding._DECODERS, "gzip", counting_factory)
    too_many = ", ".join(["gzip"] * (MAX_CONTENT_CODINGS + 1))

    with pytest.raises(httpx.DecodingError, match="at most"):
        content_decoder(httpx.Headers({"content-encoding": too_many}))

    assert constructed == 0


# ---------------------------------------------------------------------------
# BUG-14: proxy fixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://user:pass@[2001:db8::1]:8080", "[2001:db8::1]:8080"),
        ("http://user:pass@[2001:db8::1]", "2001:db8::1"),
        ("http://user:secret@[::1:8080", "http://[::1:8080"),
        ("user:secret@gate.example.com:8080", "gate.example.com:8080"),
        ("user:secret@", "<redacted>"),
    ],
)
def test_redact_proxy_url_handles_ipv6_and_malformed_credentials(raw: str, expected: str) -> None:
    redacted = redact_proxy_url(raw)
    assert "secret" not in redacted
    assert "user:pass" not in redacted
    assert redacted == expected


def test_resolve_proxy_treats_whitespace_service_proxy_as_none() -> None:
    assert resolve_proxy(make_target_config(), None, "   \t  ") is None


# ---------------------------------------------------------------------------
# ACC-1, ACC-2, ACC-3, ACC-7, PERF-3, PERF-6: url_guard, ip_policy, domain_guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://134744072/path", "8.8.8.8"),
        ("https://0x8.0x8.0x8.0x8/path", "8.8.8.8"),
        ("https://8.8.2056:8443/path", "8.8.8.8:8443"),
        ("https://[::ffff:8.8.8.8]/path", "8.8.8.8"),
        ("https://[::ffff:8.8.8.8]:8443/path", "8.8.8.8:8443"),
    ],
)
def test_url_host_label_folds_legacy_ipv4_and_ipv4_mapped_ipv6(url: str, expected: str) -> None:
    assert url_host_label(url) == expected
    origin = canonical_url_origin(url)
    assert origin is not None
    assert expected.split(":")[0] == origin[1]


@pytest.mark.parametrize(
    ("url", "expected_connect", "expected_host", "expected_sni"),
    [
        ("https://0x8.8.8.8/a", "https://8.8.8.8/a", "8.8.8.8", "8.8.8.8"),
        ("https://134744072:8443/a", "https://8.8.8.8:8443/a", "8.8.8.8:8443", "8.8.8.8"),
        (
            "https://[2001:4860:4860:0::8888]:8443/a",
            "https://[2001:4860:4860::8888]:8443/a",
            "[2001:4860:4860::8888]:8443",
            "2001:4860:4860::8888",
        ),
    ],
)
def test_resolve_public_url_normalizes_literal_sni_hostname(
    url: str,
    expected_connect: str,
    expected_host: str,
    expected_sni: str,
) -> None:
    resolved = resolve_public_url(url)
    assert resolved.connect_url == expected_connect
    assert resolved.host_header == expected_host
    assert resolved.sni_hostname == expected_sni


@pytest.mark.parametrize("bad_host", ["example.test:99999", "[::1::2]", "..."])
def test_normalize_guard_host_rejects_invalid_ports_and_malformed_hosts(bad_host: str) -> None:
    with pytest.raises(ValueError, match="Invalid host"):
        normalize_guard_host(bad_host)


def test_secret_container_redaction_covers_keys_and_invalid_yaml_blocks() -> None:
    secret = "SecretHeaderKey42"
    redacted = redact_sensitive_mapping(
        {
            "headers": {
                f"X-{secret}": "val1",
                "X-<redacted>": "val2",
            },
            "extra_headers": {secret: "val3"},
        },
        secret_values=(secret,),
    )
    assert redacted["headers"] == {"X-<redacted>": "<redacted>", "X-<redacted>#2": "<redacted>"}
    assert redacted["extra_headers"] == {"<redacted>": "<redacted>"}

    invalid_yaml = (
        "headers: {X-Custom: top-secret}\n"
        "extra_headers:\n"
        "  X-Another: also-secret\n"
        "keep: ok\n"
        "copy: &copy [1]\n"
        "ref: *copy\n"
    )
    redacted_yaml = redact_sensitive_config_text(invalid_yaml)
    assert "top-secret" not in redacted_yaml
    assert "also-secret" not in redacted_yaml
    assert "keep: ok" in redacted_yaml


def test_url_guard_removed_dead_logger_and_wrapper() -> None:
    assert not hasattr(url_guard, "logger")
    assert not hasattr(url_guard, "_ip_is_blocked")


# ---------------------------------------------------------------------------
# ACC-5 + PERF-7: subrequest_filter fixes
# ---------------------------------------------------------------------------


def test_subrequest_filter_normalizes_trailing_dot_and_unicode_and_collapses_stars() -> None:
    subrequest_filter = SubrequestFilter.for_target(
        BrowserConfig(
            block_third_party=True,
            third_party_allow_hosts=["example-cdn.test", "bücher.test"],
            block_url_patterns=["***//*/track**/*"],
        ),
        "https://www.example.test/catalog",
    )
    assert subrequest_filter is not None
    assert not subrequest_filter.blocks("https://example-cdn.test./app.js")
    assert not subrequest_filter.blocks("https://sub.example-cdn.test./app.js")
    assert not subrequest_filter.blocks("https://bücher.test/app.js")
    assert not subrequest_filter.blocks("https://cdn.bücher.test./app.js")
    assert subrequest_filter.blocks("https://www.example.test/track/pixel.gif")
    assert subrequest_filter.url_patterns == (("", "//", "/track", "/", ""),)


# ---------------------------------------------------------------------------
# PERF-4: lazy deduplicated page_cache secret scanning
# ---------------------------------------------------------------------------


def test_page_cache_readings_are_lazy_and_deduplicated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unescape_calls = 0
    real_unescape = page_cache.html_text.unescape

    def counting_unescape(value: str) -> str:
        nonlocal unescape_calls
        unescape_calls += 1
        return real_unescape(value)

    monkeypatch.setattr(page_cache.html_text, "unescape", counting_unescape)
    cache = PageCache.for_project(PageCacheMode.record, str(tmp_path), "demo")

    # Secret present verbatim: stops on raw text without touching html.unescape.
    token = activate_deployment_secret_redaction(("plain-secret",))
    try:
        stored = cache.store(
            "https://example.test/",
            "basic",
            html="<p>plain-secret &amp; more</p>",
            final_url="https://example.test/",
            status=200,
            content_type="text/html",
        )
    finally:
        reset_deployment_secret_redaction(token)
    assert stored is False
    assert unescape_calls == 0

    # Percent-encoded "+" ("%2B") decoded via unquote_plus still catches secret with space.
    token2 = activate_deployment_secret_redaction(("tok space",))
    try:
        stored2 = cache.store(
            "https://example.test/",
            "basic",
            html="<p>tok%2Bspace</p>",
            final_url="https://example.test/",
            status=200,
            content_type="text/html",
        )
    finally:
        reset_deployment_secret_redaction(token2)
    assert stored2 is False
    assert unescape_calls == 0  # No "&" in HTML or meta.

    # Identical unquote/unquote_plus results are yielded only once.
    readings = list(page_cache._readings("https://example.test/a%20b"))
    assert readings == ["https://example.test/a%20b", "https://example.test/a b"]


# ---------------------------------------------------------------------------
# DEAD-3: fetch_classifier behavior preserved
# ---------------------------------------------------------------------------


def test_fetch_classifier_preserves_akamai_consent_and_selector_miss_mappings() -> None:
    assert classify_page_signals({"html_excerpt": "Powered and protected by Akamai"}) == (
        ErrorType.challenge_page
    )
    assert classify_page_signals({"page_title": "Cookie consent"}) == ErrorType.consent_gate
    assert classify_rendered_outcome(
        {"selector_counts": {"title": 2}}, data=[{"title": ""}], has_item_selector=False,
    ) == ErrorType.selector_miss
    assert classify_rendered_outcome(
        {"selector_counts": {}}, data=[], has_item_selector=False,
    ) == ErrorType.rendered_empty


# ---------------------------------------------------------------------------
# Sanity: make_budget helper still works with basic_fetch timeout cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_basic_fetch_repeated_cancel_completes_inner_cleanup() -> None:
    server_closed = asyncio.Event()

    async def stall_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()
            await reader.read()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()
            with suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()
            server_closed.set()

    server, url = await _start_server(stall_handler)
    budget = make_budget(max_duration_seconds=5)
    task = asyncio.create_task(
        fetch_streaming_response(Fetcher, url, {"timeout": 5, "stealthy_headers": False}, budget=budget)
    )
    try:
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(server_closed.wait(), timeout=2)
    finally:
        server.close()
        await server.wait_closed()
