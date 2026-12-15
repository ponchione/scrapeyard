from __future__ import annotations

import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from urllib.parse import urlparse

import httpx
import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from scrapling import Fetcher

from scrapeyard.config.schema import FetcherType, RetryConfig, TargetConfig
from scrapeyard.engine import basic_fetch
from scrapeyard.engine.adaptive_diagnostics import (
    log_adaptive_selector_gap,
    missing_adaptive_selectors,
)
from scrapeyard.engine.basic_fetch import BasicSession, fetch_streaming_response
from scrapeyard.engine.browser_debug import browser_fetch_kwargs, response_title
from scrapeyard.engine.browser_pool import activate_browser_pool
from scrapeyard.engine.scraper import scrape_target
from scrapeyard.engine.url_guard import ResolvedPublicURL
from tests.factories import make_html_response, make_target_config
from tests.unit.browser_fakes import ScriptedBrowserSession


def _resolve_in_place(url: str) -> ResolvedPublicURL:
    """Connect to the logical URL itself, so a fake transport sees logical URLs."""
    host = urlparse(url).hostname
    assert host is not None
    return ResolvedPublicURL(url, host, host)


@pytest.mark.asyncio
async def test_fetch_page_passes_explicit_timeout_to_basic_fetcher(monkeypatch):
    target = make_target_config()
    captured_kwargs: dict[str, object] = {}

    async def _fetch_basic_response(_fetcher_cls, url, call_kwargs, **_options):
        captured_kwargs.update(call_kwargs)
        return make_html_response(url, "<h1>ok</h1>")

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.get_settings",
        lambda: SimpleNamespace(basic_fetch_timeout_seconds=12.5),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", _fetch_basic_response)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
    )

    assert result.is_success
    assert captured_kwargs["timeout"] == 12.5
    assert captured_kwargs["follow_redirects"] is False


@pytest.mark.asyncio
async def test_fetch_page_records_basic_final_url_from_response(monkeypatch):
    target = make_target_config()

    async def _fetch_basic_response(_fetcher_cls, url, _call_kwargs, **_options):
        return make_html_response(f"{url}/canonical", "<h1>ok</h1>")

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.get_settings",
        lambda: SimpleNamespace(basic_fetch_timeout_seconds=12.5),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.resolve_public_url", _resolve_in_place)
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", _fetch_basic_response)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
    )

    assert result.is_success
    assert result.debug is not None
    assert result.debug["final_url"] == "https://example.com/canonical"


@pytest.mark.asyncio
async def test_fetch_page_follows_safe_basic_redirects(monkeypatch):
    target = make_target_config()
    seen_urls: list[str] = []

    async def _fetch_basic_response(_fetcher_cls, url, _call_kwargs, **_options):
        seen_urls.append(url)
        if len(seen_urls) == 1:
            return SimpleNamespace(
                status=302,
                url=url,
                headers={"Location": "/next"},
                text="",
            )
        return make_html_response(url, "<h1>ok</h1>")

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.get_settings",
        lambda: SimpleNamespace(basic_fetch_timeout_seconds=12.5),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.resolve_public_url", _resolve_in_place)
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", _fetch_basic_response)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
    )

    assert result.is_success
    assert result.debug is not None
    assert seen_urls == ["https://example.com", "https://example.com/next"]
    assert result.debug["redirects"] == ["https://example.com/next"]
    assert result.debug["final_url"] == "https://example.com/next"


@pytest.mark.asyncio
async def test_basic_redirect_hops_rate_limit_actual_destination_hosts(monkeypatch):
    responses = iter(
        [
            SimpleNamespace(
                status=302,
                url="https://example.com/start",
                headers={"Location": "https://other.example/next"},
            ),
            make_html_response("https://other.example/next", "<h1>ok</h1>"),
        ]
    )
    limiter = AsyncMock()
    monkeypatch.setattr(
        "scrapeyard.engine.scraper.fetch_basic_response",
        AsyncMock(side_effect=lambda *_args, **_kwargs: next(responses)),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.resolve_public_url", _resolve_in_place)
    target = make_target_config("https://example.com/start")

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        rate_limiter=limiter,
        domain_rate_limit=7,
    )

    assert result.is_success
    assert limiter.acquire.await_args_list == [
        call("example.com", 7),
        call("other.example", 7),
    ]


@pytest.mark.asyncio
async def test_basic_redirect_validates_each_requested_url_once(monkeypatch):
    responses = iter(
        [
            SimpleNamespace(
                status=302,
                url="https://example.com/start",
                headers={"Location": "/next"},
            ),
            make_html_response("https://example.com/next", "<h1>ok</h1>"),
        ]
    )

    async def fetch_response(*_args, **_kwargs):
        return next(responses)

    validate = MagicMock(side_effect=_resolve_in_place)
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fetch_response)
    monkeypatch.setattr("scrapeyard.engine.scraper.resolve_public_url", validate)
    target = make_target_config("https://example.com/start")

    result = await scrape_target(target, False, RetryConfig(max_attempts=1))

    assert result.is_success
    assert [call.args[0] for call in validate.call_args_list] == [
        "https://example.com/start",
        "https://example.com/next",
    ]


@pytest.mark.asyncio
async def test_production_basic_fetch_pins_connection_to_validated_ip(monkeypatch):
    target = make_target_config("https://example.com/products")
    fetch = AsyncMock(
        return_value=make_html_response("https://93.184.216.34/products", "<h1>ok</h1>")
    )
    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda _url: SimpleNamespace(
            connect_url="https://93.184.216.34/products",
            host_header="example.com",
            sni_hostname="example.com",
        ),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fetch)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
    )

    assert result.is_success
    assert result.debug is not None
    assert fetch.await_args.args[1] == "https://93.184.216.34/products"
    assert fetch.await_args.args[2]["headers"]["Host"] == "example.com"
    assert fetch.await_args.args[2]["extensions"]["sni_hostname"] == "example.com"
    assert fetch.await_args.args[2]["header_url"] == target.url
    assert result.debug["final_url"] == target.url


@pytest.mark.asyncio
async def test_production_basic_redirects_generate_headers_from_each_logical_url(monkeypatch):
    logical_urls = [
        "https://shop.acme.com/start",
        "https://catalog.widgets.org/products",
    ]
    resolved_urls = [
        "https://93.184.216.34/start",
        "https://93.184.216.35/products",
    ]
    requests: list[tuple[str, str, str, str]] = []

    def resolve(url: str) -> ResolvedPublicURL:
        index = logical_urls.index(url)
        host = urlparse(url).hostname
        assert host is not None
        return ResolvedPublicURL(resolved_urls[index], host, host)

    def handle_http(request: httpx.Request) -> httpx.Response:
        requests.append(
            (
                str(request.url),
                request.headers["referer"],
                request.headers["host"],
                str(request.extensions["sni_hostname"]),
            )
        )
        if len(requests) == 1:
            return httpx.Response(
                302,
                headers={"Location": logical_urls[1]},
                stream=httpx.ByteStream(b""),
            )
        return httpx.Response(200, stream=httpx.ByteStream(b"<h1>ok</h1>"))

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handle_http))

    async def _fake_client(self, *_args, **_kwargs):
        return mock_client

    monkeypatch.setattr(BasicSession, "client", _fake_client)
    monkeypatch.setattr("scrapeyard.engine.scraper.resolve_public_url", resolve)
    target = TargetConfig(
        url=logical_urls[0],
        fetcher=FetcherType.basic,
        selectors={"title": "h1"},
    )

    try:
        result = await scrape_target(target, False, RetryConfig(max_attempts=1))
    finally:
        await mock_client.aclose()

    assert result.is_success
    assert requests == [
        (
            resolved_urls[0],
            "https://www.google.com/search?q=acme",
            "shop.acme.com",
            "shop.acme.com",
        ),
        (
            resolved_urls[1],
            "https://www.google.com/search?q=widgets",
            "catalog.widgets.org",
            "catalog.widgets.org",
        ),
    ]


@pytest.mark.asyncio
async def test_generated_basic_headers_preserve_explicit_referer(monkeypatch) -> None:
    captured_headers: list[tuple[bytes, bytes]] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        captured_headers.extend(request.headers.raw)
        return httpx.Response(200, stream=httpx.ByteStream(b"<h1>ok</h1>"))

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handle_http))

    async def _fake_client(self, *_args, **_kwargs):
        return mock_client

    monkeypatch.setattr(BasicSession, "client", _fake_client)
    try:
        await fetch_streaming_response(
            Fetcher,
            "https://shop.example/products",
            {
                "headers": {"Referer": "https://caller.example/source"},
                "stealthy_headers": True,
                "timeout": 5,
            },
            budget=None,
        )
    finally:
        await mock_client.aclose()

    referer_headers = [
        (name.decode(), value.decode())
        for name, value in captured_headers
        if name.lower() == b"referer"
    ]
    assert referer_headers == [("Referer", "https://caller.example/source")]


async def _capture_basic_wire_headers(
    monkeypatch,
    *,
    headers: dict[str, str] | None = None,
    stealthy_headers: bool = True,
) -> list[tuple[str, str]]:
    captured_headers: list[tuple[str, str]] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        captured_headers.extend(
            (name.decode(), value.decode()) for name, value in request.headers.raw
        )
        return httpx.Response(200, stream=httpx.ByteStream(b"<h1>ok</h1>"))

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handle_http))

    async def _fake_client(self, *_args, **_kwargs):
        return mock_client

    monkeypatch.setattr(BasicSession, "client", _fake_client)
    try:
        call_kwargs: dict[str, object] = {
            "stealthy_headers": stealthy_headers,
            "timeout": 5,
        }
        if headers is not None:
            call_kwargs["headers"] = headers
        await fetch_streaming_response(
            Fetcher,
            "https://shop.example/products",
            call_kwargs,
            budget=None,
        )
    finally:
        await mock_client.aclose()
    return captured_headers


def _assert_unique_header_names(raw_headers: list[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
    by_lower: dict[str, list[tuple[str, str]]] = {}
    for name, value in raw_headers:
        by_lower.setdefault(name.lower(), []).append((name, value))
    duplicates = {k: v for k, v in by_lower.items() if len(v) > 1}
    assert duplicates == {}, f"duplicate headers emitted: {duplicates}"
    return by_lower


@pytest.mark.asyncio
async def test_stealthy_basic_headers_normalize_sec_fetch_with_generated_referer(monkeypatch) -> None:
    captured = await _capture_basic_wire_headers(monkeypatch, stealthy_headers=True)
    by_lower = _assert_unique_header_names(captured)

    assert by_lower["referer"] == [("referer", "https://www.google.com/search?q=example")]
    assert by_lower["sec-fetch-site"] == [("Sec-Fetch-Site", "cross-site")]
    assert by_lower["sec-fetch-mode"] == [("Sec-Fetch-Mode", "navigate")]
    assert by_lower["sec-fetch-user"] == [("Sec-Fetch-User", "?1")]
    assert by_lower["sec-fetch-dest"] == [("Sec-Fetch-Dest", "document")]


@pytest.mark.asyncio
async def test_stealthy_basic_headers_normalize_sec_fetch_with_explicit_referer_case(
    monkeypatch,
) -> None:
    captured = await _capture_basic_wire_headers(
        monkeypatch,
        headers={"REFERER": "https://caller.example/source"},
        stealthy_headers=True,
    )
    by_lower = _assert_unique_header_names(captured)

    assert by_lower["referer"] == [("REFERER", "https://caller.example/source")]
    assert by_lower["sec-fetch-site"] == [("Sec-Fetch-Site", "cross-site")]
    assert by_lower["sec-fetch-mode"] == [("Sec-Fetch-Mode", "navigate")]
    assert by_lower["sec-fetch-user"] == [("Sec-Fetch-User", "?1")]
    assert by_lower["sec-fetch-dest"] == [("Sec-Fetch-Dest", "document")]


@pytest.mark.asyncio
async def test_stealthy_basic_headers_normalize_sec_fetch_without_referer(monkeypatch) -> None:
    monkeypatch.setattr(basic_fetch, "generate_convincing_referer", lambda _url: "")
    captured = await _capture_basic_wire_headers(monkeypatch, stealthy_headers=True)
    by_lower = _assert_unique_header_names(captured)

    assert "referer" not in by_lower
    assert by_lower["sec-fetch-site"] == [("Sec-Fetch-Site", "none")]
    assert by_lower["sec-fetch-mode"] == [("Sec-Fetch-Mode", "navigate")]
    assert by_lower["sec-fetch-user"] == [("Sec-Fetch-User", "?1")]
    assert by_lower["sec-fetch-dest"] == [("Sec-Fetch-Dest", "document")]


@pytest.mark.asyncio
async def test_stealthy_basic_headers_deduplicate_lowercase_generated_sec_fetch(monkeypatch) -> None:
    monkeypatch.setattr(
        basic_fetch,
        "generate_headers",
        lambda browser_mode=False: {
            "User-Agent": "TestAgent/1.0",
            "sec-fetch-site": "?1",
            "sec-fetch-mode": "same-site",
            "sec-fetch-user": "document",
            "sec-fetch-dest": "navigate",
        },
    )
    captured = await _capture_basic_wire_headers(monkeypatch, stealthy_headers=True)
    by_lower = _assert_unique_header_names(captured)

    assert by_lower["sec-fetch-site"] == [("Sec-Fetch-Site", "cross-site")]
    assert by_lower["sec-fetch-mode"] == [("Sec-Fetch-Mode", "navigate")]
    assert by_lower["sec-fetch-user"] == [("Sec-Fetch-User", "?1")]
    assert by_lower["sec-fetch-dest"] == [("Sec-Fetch-Dest", "document")]


@pytest.mark.asyncio
async def test_stealthy_basic_headers_preserve_explicit_sec_fetch_overrides_case_insensitively(
    monkeypatch,
) -> None:
    captured = await _capture_basic_wire_headers(
        monkeypatch,
        headers={
            "sec-fetch-site": "same-origin",
            "SEC-FETCH-MODE": "cors",
        },
        stealthy_headers=True,
    )
    by_lower = _assert_unique_header_names(captured)

    assert by_lower["sec-fetch-site"] == [("sec-fetch-site", "same-origin")]
    assert by_lower["sec-fetch-mode"] == [("SEC-FETCH-MODE", "cors")]
    assert by_lower["sec-fetch-user"] == [("Sec-Fetch-User", "?1")]
    assert by_lower["sec-fetch-dest"] == [("Sec-Fetch-Dest", "document")]


@pytest.mark.asyncio
async def test_stealthy_basic_headers_preserve_all_sec_fetch_overrides_without_referer(
    monkeypatch,
) -> None:
    monkeypatch.setattr(basic_fetch, "generate_convincing_referer", lambda _url: "")
    captured = await _capture_basic_wire_headers(
        monkeypatch,
        headers={
            "sec-fetch-site": "same-site",
            "Sec-Fetch-Mode": "no-cors",
            "sec-fetch-user": "?0",
            "SEC-FETCH-DEST": "empty",
        },
        stealthy_headers=True,
    )
    by_lower = _assert_unique_header_names(captured)

    assert "referer" not in by_lower
    assert by_lower["sec-fetch-site"] == [("sec-fetch-site", "same-site")]
    assert by_lower["sec-fetch-mode"] == [("Sec-Fetch-Mode", "no-cors")]
    assert by_lower["sec-fetch-user"] == [("sec-fetch-user", "?0")]
    assert by_lower["sec-fetch-dest"] == [("SEC-FETCH-DEST", "empty")]


@pytest.mark.asyncio
async def test_non_stealthy_basic_headers_do_not_inject_sec_fetch(monkeypatch) -> None:
    captured = await _capture_basic_wire_headers(monkeypatch, stealthy_headers=False)
    by_lower = _assert_unique_header_names(captured)

    assert "referer" not in by_lower
    assert "sec-fetch-site" not in by_lower
    assert "sec-fetch-mode" not in by_lower
    assert "sec-fetch-user" not in by_lower
    assert "sec-fetch-dest" not in by_lower


@pytest.mark.asyncio
async def test_fetch_page_blocks_basic_redirects_to_non_public_destinations(monkeypatch):
    target = TargetConfig(
        url="https://example.com",
        fetcher=FetcherType.basic,
        selectors={"title": "h1"},
    )

    async def _fetch_basic_response(_fetcher_cls, url, _call_kwargs, **_options):
        return SimpleNamespace(
            status=302,
            url=url,
            headers={"Location": "http://127.0.0.1/private"},
            text="",
        )

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.get_settings",
        lambda: SimpleNamespace(basic_fetch_timeout_seconds=12.5),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", _fetch_basic_response)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
    )

    assert result.is_failed
    assert "non-public" in (result.error_detail or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "proxy_url",
    [None, "http://proxy.example:8080"],
    ids=["direct", "proxied"],
)
async def test_fetch_page_requires_resolved_dns_for_basic_fetches(monkeypatch, proxy_url):
    target = make_target_config("https://unresolved.example")

    def _raise_gaierror(*_args, **_kwargs):
        raise socket.gaierror

    fetch = AsyncMock()
    monkeypatch.setattr("scrapeyard.engine.url_guard.socket.getaddrinfo", _raise_gaierror)
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fetch)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
        proxy_url=proxy_url,
    )

    assert result.is_failed
    assert "could not be resolved" in (result.error_detail or "")
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_browser_fetch_performs_one_navigation_without_http_preflight(monkeypatch):
    target = TargetConfig(
        url="https://example.com/products",
        fetcher=FetcherType.dynamic,
        selectors={"title": "h1"},
    )
    browser_fetch = AsyncMock(
        return_value=(make_html_response(target.url, "<h1>ok</h1>"), {})
    )
    basic_fetch = AsyncMock()
    responses_observed = 0

    def observe_response() -> None:
        nonlocal responses_observed
        responses_observed += 1

    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_browser_response", browser_fetch)
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", basic_fetch)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
        response_observer=observe_response,
    )

    assert result.is_success
    browser_fetch.assert_awaited_once()
    assert browser_fetch.await_args.args[1] == target.url
    basic_fetch.assert_not_awaited()
    assert responses_observed == 1


@pytest.mark.asyncio
async def test_browser_navigation_rate_limits_immediately_before_fetch(monkeypatch):
    target = TargetConfig(
        url="https://example.com/products",
        fetcher=FetcherType.dynamic,
        selectors={"title": "h1"},
    )
    events: list[str] = []
    limiter = AsyncMock()

    async def acquire(*_args):
        events.append("acquire")

    async def browser_fetch(*_args, **_kwargs):
        events.append("navigate")
        return make_html_response(target.url, "<h1>ok</h1>"), {}

    limiter.acquire.side_effect = acquire
    monkeypatch.setattr("scrapeyard.engine.scraper._assert_fetch_url", AsyncMock())
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_browser_response", browser_fetch)

    result = await scrape_target(
        target,
        False,
        RetryConfig(max_attempts=1),
        adaptive_dir="/tmp/adaptive",
        rate_limiter=limiter,
        domain_rate_limit=4,
    )

    assert result.is_success
    assert events == ["acquire", "navigate"]
    limiter.acquire.assert_awaited_once_with("example.com", 4)


@pytest.mark.asyncio
async def test_browser_navigation_timeout_retries_the_complete_adapter_boundary(monkeypatch):
    target = TargetConfig(
        url="https://example.com/products",
        fetcher=FetcherType.dynamic,
        selectors={"title": "h1"},
    )
    limiter = AsyncMock()
    attempts = 0

    async def timeout_then_success_fetch(url, _kwargs, _route_handler):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PlaywrightTimeoutError("page.goto timed out")
        return make_html_response(url, "<h1>ok</h1>")

    session = ScriptedBrowserSession(timeout_then_success_fetch)

    class _SingleSessionPool:
        async def acquire(self, *_args):
            return session

        async def release(self, _session):
            return None

    monkeypatch.setattr("scrapeyard.engine.scraper._assert_fetch_url", AsyncMock())

    with activate_browser_pool(_SingleSessionPool()):  # type: ignore[arg-type]
        result = await scrape_target(
            target,
            False,
            RetryConfig(max_attempts=2, backoff_max=0),
            adaptive_dir="/tmp/adaptive",
            rate_limiter=limiter,
            domain_rate_limit=4,
        )

    assert result.is_success
    assert attempts == 2
    assert limiter.acquire.await_args_list == [call("example.com", 4)] * 2


def test_browser_fetch_kwargs_includes_optional_browser_overrides_and_proxy():
    target = TargetConfig(
        url="https://example.com",
        fetcher=FetcherType.dynamic,
        browser={
            "timeout_ms": 90000,
            "disable_resources": False,
            "network_idle": True,
            "stealth": True,
            "hide_canvas": True,
            "real_chrome": True,
            "cdp_url": "ws://browser.example/devtools/browser/abc",
            "nstbrowser_mode": True,
            "useragent": "ua-test",
            "extra_headers": {"X-Test": "1"},
            "wait_for_selector": ".product-card",
            "wait_ms": 1200,
        },
        selectors={"title": "h1"},
    )

    kwargs = browser_fetch_kwargs(target, FetcherType.dynamic, proxy_url="http://proxy.local:8080")

    assert kwargs == {
        "timeout": 90000,
        "disable_resources": False,
        "network_idle": True,
        "stealth": True,
        "hide_canvas": True,
        "real_chrome": True,
        "cdp_url": "ws://browser.example/devtools/browser/abc",
        "nstbrowser_mode": True,
        "useragent": "ua-test",
        "extra_headers": {"X-Test": "1"},
        "wait_selector": ".product-card",
        "wait": 1200,
        "proxy": "http://proxy.local:8080",
    }


def test_stealthy_browser_fetch_kwargs_includes_optional_stealthy_overrides_and_proxy():
    target = TargetConfig(
        url="https://example.com",
        fetcher=FetcherType.stealthy,
        browser={
            "timeout_ms": 90000,
            "disable_resources": False,
            "network_idle": True,
            "stealth": True,
            "hide_canvas": True,
            "real_chrome": True,
            "cdp_url": "ws://browser.example/devtools/browser/abc",
            "nstbrowser_mode": True,
            "humanize": 1.25,
            "os_randomize": True,
            "geoip": True,
            "disable_ads": True,
            "additional_arguments": {"window": [1920, 1080]},
            "useragent": "ua-test",
            "extra_headers": {"X-Test": "1"},
            "wait_for_selector": ".product-card",
            "wait_ms": 1200,
        },
        selectors={"title": "h1"},
    )

    kwargs = browser_fetch_kwargs(target, FetcherType.stealthy, proxy_url="http://proxy.local:8080")

    assert kwargs == {
        "timeout": 90000,
        "disable_resources": False,
        "network_idle": True,
        "humanize": 1.25,
        "os_randomize": True,
        "geoip": True,
        "disable_ads": True,
        "additional_arguments": {"window": [1920, 1080]},
        "extra_headers": {"X-Test": "1"},
        "wait_selector": ".product-card",
        "wait": 1200,
        "proxy": "http://proxy.local:8080",
    }


def test_response_title_prefers_explicit_title_attribute():
    page = type("Page", (), {"title": "  Product title  "})()

    assert response_title(page) == "Product title"


def test_missing_adaptive_selectors_returns_all_selectors_when_no_rows_extracted():
    target = TargetConfig(
        url="https://example.com",
        fetcher=FetcherType.basic,
        selectors={"title": "h1", "price": ".price"},
    )

    missing = missing_adaptive_selectors(target, [])

    assert missing == ["title", "price"]


def test_missing_adaptive_selectors_ignores_present_values_and_flags_empty_ones():
    target = TargetConfig(
        url="https://example.com",
        fetcher=FetcherType.basic,
        selectors={"title": "h1", "price": ".price", "sku": ".sku"},
    )

    missing = missing_adaptive_selectors(
        target,
        [
            {"title": "Scope", "price": "", "sku": None},
            {"title": "Mount", "price": [], "sku": None},
        ],
    )

    assert missing == ["price", "sku"]


def test_log_adaptive_selector_gap_redacts_target_url_secrets(caplog):
    caplog.set_level(logging.INFO, logger="scrapeyard.engine.adaptive_diagnostics")
    target = TargetConfig(
        url="https://user:pass@example.com/products?api_key=secret&page=2",
        fetcher=FetcherType.basic,
        selectors={"title": "h1", "price": ".price"},
    )

    log_adaptive_selector_gap(target, [{"title": "Scope", "price": ""}])

    assert "user:pass" not in caplog.text
    assert "api_key=secret" not in caplog.text
    assert "https://example.com/products?api_key=<redacted>&page=<redacted>" in caplog.text
