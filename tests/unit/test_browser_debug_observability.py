from __future__ import annotations

import asyncio
import gc
import random
import re
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from scrapling import PlayWrightFetcher
from scrapling.engines.toolbelt.custom import Response, ResponseEncoding

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.config.schema import FetcherType, TargetConfig
from scrapeyard.engine.browser_debug import (
    BrowserPageActionError,
    BrowserTransportTimeout,
    capture_browser_state,
    default_debug_blob,
    fetch_browser_response,
    populate_fetch_debug,
    run_browser_actions,
    truncate_text,
)
from scrapeyard.engine.fetch_classifier import classify_page_signals
from scrapeyard.engine.url_guard import UnsafeURLError, URLResolutionError
from scrapeyard.models.job import ErrorType
from scrapeyard.queue.browser_limiter import BrowserExecutionLimiter
from tests.unit.browser_fakes import ScriptedBrowserSession


def _target(
    url: str = "https://example.com",
    *,
    fetcher: FetcherType = FetcherType.dynamic,
    browser: dict | None = None,
) -> TargetConfig:
    kwargs = {} if browser is None else {"browser": browser}
    return TargetConfig(url=url, fetcher=fetcher, selectors={"title": "h1"}, **kwargs)


def _mock_page(
    url: str = "https://example.com/final",
    *,
    title: str = "Example",
    html: str = "<html>ok</html>",
    screenshot: bytes | None = None,
) -> MagicMock:
    page = MagicMock()
    page.url = url
    page.title = AsyncMock(return_value=title)
    page.evaluate = AsyncMock(return_value=html)
    if screenshot is not None:
        page.screenshot = AsyncMock(return_value=screenshot)
    return page


def _swallowing_fetch(page: MagicMock):
    async def _fetch(url: str, kwargs, _route_handler):
        try:
            await kwargs["page_action"](page)
        except Exception:
            pass
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    return _fetch


def _debug_budget(max_bytes: int) -> RunBudget:
    return RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=1000,
        max_extracted_records=100,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=max_bytes,
    )


async def test_browser_timeout_translation_preserves_cause_and_debug() -> None:
    target = _target()
    upstream = PlaywrightTimeoutError("page.goto timed out")
    upstream.debug = {"navigation_stage": "goto"}

    async def timeout_fetch(_url, _kwargs, _route_handler):
        raise upstream

    with pytest.raises(BrowserTransportTimeout) as exc_info:
        await fetch_browser_response(
            ScriptedBrowserSession(timeout_fetch),
            target.url,
            target,
            FetcherType.dynamic,
            {},
            None,
        )

    assert exc_info.value.__cause__ is upstream
    assert exc_info.value.debug == {"navigation_stage": "goto"}


class FakeConsoleMessage:
    def __init__(self, msg_type: str, text: str):
        self.type = msg_type
        self.text = text


class FakeRequestFailure:
    def __init__(self, error_text: str):
        self.error_text = error_text


class FakeRequest:
    def __init__(self, url: str, method: str, resource_type: str, error_text: str):
        self.url = url
        self.method = method
        self.resource_type = resource_type
        self._failure = FakeRequestFailure(error_text)

    def failure(self):
        return self._failure


class FakeRoute:
    def __init__(
        self,
        url: str,
        resource_type: str,
        headers: dict[str, str] | None = None,
        *,
        top_level_navigation: bool = False,
    ):
        self.request = SimpleNamespace(
            url=url,
            resource_type=resource_type,
            headers=headers or {},
            is_navigation_request=lambda: top_level_navigation,
            frame=SimpleNamespace(parent_frame=None),
        )
        self.aborted = False
        self.continued = False
        self.continued_headers: dict[str, str] | None = None

    async def abort(self):
        self.aborted = True

    async def continue_(self, **kwargs):
        self.continued = True
        self.continued_headers = kwargs.get("headers")


@pytest.mark.asyncio
@pytest.mark.parametrize("fetcher_type", [FetcherType.dynamic, FetcherType.stealthy])
async def test_capture_browser_state_collects_bounded_console_and_request_failures(
    fetcher_type: FetcherType,
) -> None:
    target = _target(fetcher=fetcher_type)
    capture = default_debug_blob(fetcher_type, target, target.url)
    page = _mock_page()
    registered_handlers: dict[str, Callable[[object], None]] = {}
    page.on = MagicMock(
        side_effect=lambda event_name, handler: registered_handlers.setdefault(event_name, handler)
    )

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=None,
        capture=capture,
    )

    assert {"console", "requestfailed"} <= set(registered_handlers)
    long_text = "x" * 500
    for idx in range(25):
        registered_handlers["console"](FakeConsoleMessage("warning", f"console-{idx}-{long_text}"))
        registered_handlers["requestfailed"](
            FakeRequest(
                url=f"https://cdn.example.com/asset-{idx}.js",
                method="GET",
                resource_type="script",
                error_text=f"failure-{idx}-{long_text}",
            )
        )

    assert len(capture["console_messages"]) == 20
    assert len(capture["request_failures"]) == 20
    assert capture["console_messages"][0]["text"].startswith("console-5-")
    assert capture["console_messages"][-1]["text"].startswith("console-24-")
    assert capture["request_failures"][0]["url"] == "https://cdn.example.com/asset-5.js"
    assert capture["request_failures"][-1]["error_text"].startswith("failure-24-")
    assert len(capture["console_messages"][-1]["text"]) < len(f"console-24-{long_text}")
    assert len(capture["request_failures"][-1]["error_text"]) < len(f"failure-24-{long_text}")


@pytest.mark.asyncio
async def test_capture_browser_state_redacts_observability_urls() -> None:
    target = _target()
    capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    page = _mock_page()
    registered_handlers: dict[str, Callable[[object], None]] = {}
    page.on = MagicMock(
        side_effect=lambda event_name, handler: registered_handlers.setdefault(event_name, handler)
    )

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=None,
        capture=capture,
    )

    registered_handlers["console"](
        FakeConsoleMessage("error", "failed https://user:pass@example.com?api_key=secret")
    )
    registered_handlers["requestfailed"](
        FakeRequest(
            url="https://user:pass@cdn.example.com/asset.js?access_token=secret",
            method="GET",
            resource_type="script",
            error_text="failed https://example.com/asset.js?session_id=abc",
        )
    )

    assert capture["console_messages"][0]["text"] == (
        "failed https://example.com?api_key=<redacted>"
    )
    assert capture["request_failures"][0]["url"] == (
        "https://cdn.example.com/asset.js?access_token=<redacted>"
    )
    assert capture["request_failures"][0]["error_text"] == (
        "failed https://example.com/asset.js?session_id=<redacted>"
    )


def test_default_debug_blob_redacts_sensitive_browser_settings() -> None:
    target = _target(
        browser={
            "extra_headers": {"Authorization": "Bearer secret", "X-Test": "visible"},
            "additional_arguments": {"locale": "en-US"},
        }
    )

    debug = default_debug_blob(FetcherType.dynamic, target, target.url)

    assert debug["browser_settings"]["extra_headers"] == {
        "Authorization": "<redacted>",
        "X-Test": "<redacted>",
    }
    assert debug["browser_settings"]["additional_arguments"] == {"locale": "en-US"}


@pytest.mark.asyncio
async def test_capture_browser_state_runs_configured_browser_actions() -> None:
    target = _target(
        browser={
            "actions": [
                {"type": "click", "selector": "#accept", "timeout_ms": 1000, "wait_ms": 50},
                {"type": "wait_for_selector", "selector": ".product-card", "timeout_ms": 2000},
                {"type": "scroll", "times": 2, "pixels": 800, "wait_ms": 10},
                {
                    "type": "repeat_click",
                    "selector": "button.load-more",
                    "max_times": 2,
                    "wait_for_selector": ".product-card",
                    "wait_ms": 25,
                    "optional": True,
                },
            ]
        }
    )
    capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    page = _mock_page()
    page.locator.return_value.click = AsyncMock(return_value=None)
    page.wait_for_selector = AsyncMock(return_value=None)
    page.wait_for_timeout = AsyncMock(return_value=None)
    page.mouse.wheel = AsyncMock(return_value=None)

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=None,
        capture=capture,
    )

    assert [c.args for c in page.locator.call_args_list] == [
        ("#accept",),
        ("button.load-more",),
        ("button.load-more",),
    ]
    assert page.locator.return_value.click.await_count == 3
    assert page.wait_for_selector.await_count == 3
    assert page.wait_for_selector.await_args_list[0].args == (".product-card",)
    assert page.mouse.wheel.await_count == 2
    assert page.wait_for_timeout.await_count == 5


@pytest.mark.asyncio
async def test_click_selector_omits_timeout_when_configured_as_none() -> None:
    target = _target(browser={"click_selector": "#accept", "click_timeout_ms": None})
    capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    page = _mock_page(url=target.url)
    page.locator.return_value.click = AsyncMock(return_value=None)

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=None,
        capture=capture,
    )

    page.locator.assert_called_once_with("#accept")
    page.locator.return_value.click.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_optional_repeat_click_stops_without_raising_when_button_disappears() -> None:
    target = _target(
        browser={
            "actions": [
                {
                    "type": "repeat_click",
                    "selector": "button.load-more",
                    "max_times": 3,
                    "optional": True,
                }
            ]
        }
    )
    page = MagicMock()
    page.locator.return_value.click = AsyncMock(side_effect=TimeoutError())

    assert target.browser is not None
    await run_browser_actions(page, target.browser.actions)

    page.locator.assert_called_once_with("button.load-more")
    page.locator.return_value.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_browser_response_raises_and_redacts_swallowed_page_action_failures() -> None:
    target = _target(browser={"actions": [{"type": "click", "selector": "#accept"}]})
    page = MagicMock()
    page.locator.return_value.click = AsyncMock(
        side_effect=RuntimeError("failed https://user:pass@example.com/hook?api_key=secret")
    )

    with pytest.raises(BrowserPageActionError) as exc_info:
        await fetch_browser_response(
            ScriptedBrowserSession(_swallowing_fetch(page)),
            target.url,
            target,
            FetcherType.dynamic,
            {},
            artifacts_dir=None,
        )

    assert exc_info.value.debug["page_action_error"]["exception_type"] == "RuntimeError"
    message = str(exc_info.value)
    debug_message = exc_info.value.debug["page_action_error"]["message"]
    for text in (message, debug_message):
        assert "user:pass" not in text
        assert "api_key=secret" not in text
    assert "https://example.com/hook?api_key=<redacted>" in message


@pytest.mark.asyncio
async def test_fetch_browser_response_blocks_non_public_browser_routes() -> None:
    target = _target(browser={"disable_resources": False})
    route = FakeRoute("http://127.0.0.1/private", "document")

    async def route_fetch(url: str, kwargs, route_handler):
        assert kwargs["disable_resources"] is True
        await route_handler(route)
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    with pytest.raises(UnsafeURLError, match="non-public"):
        await fetch_browser_response(
            ScriptedBrowserSession(route_fetch),
            target.url,
            target,
            FetcherType.dynamic,
            {},
            artifacts_dir=None,
        )

    assert route.aborted is True
    assert route.continued is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_url", "request_url", "expect_credentials"),
    [
        ("https://example.com/start", "https://example.com/redirected", True),
        ("https://example.com/start", "https://example.com:443/redirected", True),
        ("https://example.com/start", "https://sub.example.com/resource", False),
        ("https://example.com/start", "https://attacker.example/resource", False),
        ("https://example.com/start", "http://example.com/downgrade", False),
        ("https://bücher.example/start", "https://xn--bcher-kva.example/redirected", True),
        ("https://bücher.example/start", "https://xn--bcher-kva.example:443/redirected", True),
        ("https://bücher.example/start", "https://xn--caf-dma.example/resource", False),
        ("https://bücher.example/start", "https://xn--bcher-kva.example:8443/resource", False),
        ("https://bücher.example/start", "http://xn--bcher-kva.example/resource", False),
    ],
)
async def test_browser_extra_headers_are_scoped_to_canonical_target_origin(
    target_url: str,
    request_url: str,
    expect_credentials: bool,
) -> None:
    extra_headers = {
        "Authorization": "Bearer target-secret",
        "X-API-Key": "api-secret",
        "X-Shared": "deployment-secret",
    }
    target = _target(
        url=target_url,
        browser={"disable_resources": False, "extra_headers": extra_headers},
    )
    route = FakeRoute(request_url, "document", headers={"Accept": "text/html", **extra_headers})

    async def route_fetch(url: str, _kwargs, route_handler):
        await route_handler(route)
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    await fetch_browser_response(
        ScriptedBrowserSession(route_fetch),
        target.url,
        target,
        FetcherType.dynamic,
        {},
        artifacts_dir=None,
    )

    assert route.continued is True
    assert route.continued_headers == (None if expect_credentials else {"Accept": "text/html"})


@pytest.mark.asyncio
async def test_blocked_browser_request_diagnostics_are_bounded_and_redacted() -> None:
    target = _target(browser={"disable_resources": False})
    routes = [
        FakeRoute(
            "http://user:password@127.0.0.1/" + ("x" * 400) + f"?api_key=secret-{index}",
            "document",
        )
        for index in range(25)
    ]

    async def route_fetch(_url: str, _kwargs, route_handler):
        last_error: UnsafeURLError | None = None
        for route in routes:
            try:
                await route_handler(route)
            except UnsafeURLError as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    with pytest.raises(UnsafeURLError) as exc_info:
        await fetch_browser_response(
            ScriptedBrowserSession(route_fetch),
            target.url,
            target,
            FetcherType.dynamic,
            {},
            artifacts_dir=None,
        )

    blocked = exc_info.value.debug["blocked_requests"]
    assert len(blocked) == 20
    assert blocked[0]["url"].endswith("...")
    assert all(len(entry["url"]) <= 300 for entry in blocked)
    assert all("user:password" not in entry["url"] for entry in blocked)
    assert all("secret-" not in entry["url"] for entry in blocked)


@pytest.mark.asyncio
async def test_fetch_browser_response_can_require_resolved_browser_route_dns(monkeypatch) -> None:
    target = _target(browser={"disable_resources": False})
    route = FakeRoute("https://unresolved.example/", "document", top_level_navigation=True)

    def _raise_gaierror(*_args, **_kwargs):
        raise socket.gaierror

    async def route_fetch(url: str, _kwargs, route_handler):
        await route_handler(route)
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    monkeypatch.setattr("scrapeyard.engine.url_guard.socket.getaddrinfo", _raise_gaierror)

    with pytest.raises(URLResolutionError, match="could not be resolved"):
        await fetch_browser_response(
            ScriptedBrowserSession(route_fetch),
            target.url,
            target,
            FetcherType.dynamic,
            {},
            artifacts_dir=None,
            require_resolved_dns=True,
        )

    assert route.aborted is True
    assert route.continued is False


@pytest.mark.asyncio
async def test_unresolved_browser_subrequest_is_dropped_without_failing_the_page(
    monkeypatch,
) -> None:
    target = _target(browser={"disable_resources": False})
    dead = [
        FakeRoute("https://user:password@dead.example/pixel.png?api_key=secret", "image"),
        FakeRoute("https://dead-frame.example/widget", "document"),
    ]
    live = FakeRoute("https://8.8.8.8/app.js", "script")

    def _resolve(host, *_args, **_kwargs):
        if str(host).startswith("dead"):
            raise socket.gaierror
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    async def route_fetch(url: str, _kwargs, route_handler):
        for route in (*dead, live):
            await route_handler(route)
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    monkeypatch.setattr("scrapeyard.engine.url_guard.socket.getaddrinfo", _resolve)

    _response, capture = await fetch_browser_response(
        ScriptedBrowserSession(route_fetch),
        target.url,
        target,
        FetcherType.dynamic,
        {},
        artifacts_dir=None,
        require_resolved_dns=True,
    )

    assert [(route.aborted, route.continued) for route in dead] == [(True, False)] * 2
    assert (live.aborted, live.continued) == (False, True)
    assert capture["blocked_requests"] == [
        {"kind": "unresolved_request", "url": "https://dead.example/pixel.png?api_key=<redacted>"},
        {"kind": "unresolved_request", "url": "https://dead-frame.example/widget"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("browser_config", "expected_aborted", "expected_continued"),
    [({"disable_resources": False}, False, True), (None, True, False)],
)
async def test_fetch_browser_response_applies_configured_resource_blocking(
    browser_config: dict[str, bool] | None,
    expected_aborted: bool,
    expected_continued: bool,
) -> None:
    route = FakeRoute("https://8.8.8.8/pixel.png", "image")
    target = _target(browser=browser_config)

    async def route_fetch(url: str, _kwargs, route_handler):
        await route_handler(route)
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    await fetch_browser_response(
        ScriptedBrowserSession(route_fetch),
        target.url,
        target,
        FetcherType.dynamic,
        {},
        artifacts_dir=None,
    )

    assert route.aborted is expected_aborted
    assert route.continued is expected_continued


@pytest.mark.asyncio
async def test_non_public_final_url_rejected_even_when_swallowed_and_before_content_capture() -> None:
    target = _target()
    page = _mock_page(url="http://127.0.0.1/private", title="Private", html="<html>private</html>")

    with pytest.raises(UnsafeURLError, match="non-public"):
        await fetch_browser_response(
            ScriptedBrowserSession(_swallowing_fetch(page)),
            target.url,
            target,
            FetcherType.dynamic,
            {},
            artifacts_dir=None,
        )

    page.title.assert_not_awaited()
    page.evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_browser_debug_budget_omits_screenshot_that_does_not_fit(tmp_path) -> None:
    target = _target()
    capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    page = _mock_page(url=target.url, html="abc", screenshot=b"1234")
    budget = _debug_budget(5)

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=str(tmp_path / "artifacts"),
        capture=capture,
        budget=budget,
    )

    assert capture["html_excerpt"] == "abc"
    assert capture["screenshot_path"] is None
    assert capture["debug_artifact_limits"] == [
        {
            "limit_name": "browser_debug_bytes",
            "configured_limit": 5,
            "requested_amount": 4,
            "stored_amount": 0,
            "artifact": "screenshot",
            "action": "omitted",
        }
    ]
    assert list(tmp_path.rglob("*.png")) == []
    assert budget.browser_debug_bytes == 3


@pytest.mark.asyncio
async def test_browser_debug_budget_truncates_excerpt_at_utf8_boundary() -> None:
    target = _target()
    capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    page = _mock_page(url=target.url, html="cafés")
    budget = _debug_budget(4)

    await capture_browser_state(
        page,
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=None,
        capture=capture,
        budget=budget,
    )

    assert capture["html_excerpt"] == "caf"
    assert capture["debug_artifact_limits"][0]["action"] == "truncated"
    assert capture["debug_artifact_limits"][0]["requested_amount"] == 6
    assert capture["debug_artifact_limits"][0]["stored_amount"] == 4
    assert budget.browser_debug_bytes == 4


@pytest.mark.asyncio
async def test_browser_screenshot_boundary_and_replacement_charge(tmp_path) -> None:
    target = _target()
    artifacts_dir = str(tmp_path / "artifacts")

    exact_capture = default_debug_blob(FetcherType.dynamic, target, target.url)
    exact_budget = _debug_budget(4)
    await capture_browser_state(
        _mock_page(url=target.url, html="", screenshot=b"1234"),
        browser=target.browser,
        fetcher_type=FetcherType.dynamic,
        artifacts_dir=artifacts_dir,
        capture=exact_capture,
        budget=exact_budget,
    )
    screenshot_path = Path(exact_capture["screenshot_path"])
    assert screenshot_path.read_bytes() == b"1234"
    assert list(screenshot_path.parent.glob(".*.tmp")) == []
    assert exact_budget.browser_debug_bytes == 4

    # Pages of one target share a screenshot path: only the bytes on disk count.
    replace_budget = _debug_budget(10)
    for payload in (b"123456", b"1234"):
        capture = default_debug_blob(FetcherType.dynamic, target, target.url)
        await capture_browser_state(
            _mock_page(url=target.url, html="", screenshot=payload),
            browser=target.browser,
            fetcher_type=FetcherType.dynamic,
            artifacts_dir=str(tmp_path / "replace"),
            capture=capture,
            budget=replace_budget,
        )
    assert Path(capture["screenshot_path"]).read_bytes() == b"1234"
    assert replace_budget.browser_debug_bytes == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["budget_timeout", "outer_cancel"])
async def test_browser_limiter_held_until_cancellation_acknowledged(trigger: str) -> None:
    target = _target()
    budget = RunBudget(
        max_duration_seconds=0.01 if trigger == "budget_timeout" else 10,
        max_fetched_bytes=1000,
        max_extracted_records=100,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=1024,
        **({"clock": lambda: 0.0} if trigger == "budget_timeout" else {}),
    )
    limiter = BrowserExecutionLimiter(1)
    fetch_started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    release_fetch = asyncio.Event()
    second_acquired = asyncio.Event()

    async def cancellation_resistant_fetch(url: str, _kwargs, _route_handler):
        fetch_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await release_fetch.wait()
        return SimpleNamespace(status=200, url=url, text="<html>ok</html>")

    async def first_browser() -> None:
        async with limiter.slot():
            await fetch_browser_response(
                ScriptedBrowserSession(cancellation_resistant_fetch),
                target.url,
                target,
                FetcherType.dynamic,
                {},
                artifacts_dir=None,
                budget=budget,
            )

    async def second_browser() -> None:
        async with limiter.slot():
            second_acquired.set()

    first = asyncio.create_task(first_browser())
    if trigger == "outer_cancel":
        await fetch_started.wait()
        first.cancel()
        await cancellation_seen.wait()
        first.cancel()
    else:
        await asyncio.wait_for(cancellation_seen.wait(), timeout=1)

    second = asyncio.create_task(second_browser())
    await asyncio.sleep(0)
    assert limiter.active == 1
    assert not first.done()
    assert not second_acquired.is_set()

    release_fetch.set()
    if trigger == "budget_timeout":
        with pytest.raises(BudgetExceeded) as exc_info:
            await first
        assert exc_info.value.limit_name is BudgetLimitName.run_duration_seconds
    else:
        with pytest.raises(asyncio.CancelledError):
            await first
    await second
    assert second_acquired.is_set()
    assert limiter.active == 0


def _reference_truncate(value: str, limit: int) -> str:
    normalized = re.sub(r"\s+", " ", value).strip()
    return normalized if len(normalized) <= limit else normalized[: limit - 3] + "..."


def test_truncate_text_matches_normalizing_the_whole_value() -> None:
    rng = random.Random(0)
    pieces = ["word", " ", "\n", "\t", "\u00a0", "\u3000", "é", "  \n  "]
    for _ in range(100):
        limit = rng.choice([0, 1, 2, 3, 4, 10, 50])
        length = rng.choice(
            [limit, limit + 1, limit + 2, 4 * limit, 4 * limit + 1, rng.randrange(20 * limit + 5)]
        )
        weights = [rng.random() for _ in pieces]
        value = "".join(rng.choices(pieces, weights=weights, k=length))
        assert truncate_text(value, limit) == _reference_truncate(value, limit)


def test_basic_page_debug_serializes_the_document_once(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "<html><head><title> Catalog  page </title></head><body>" + "<p>item</p>\n" * 500
    response = Response(
        url="https://www.example.test/",
        text=body,
        body=body.encode(),
        status=200,
        reason="OK",
        cookies={},
        headers={},
        request_headers={},
        encoding="utf-8",
    )
    serialized = MagicMock(side_effect=lambda: Response.html_content.fget(response))
    monkeypatch.setattr(Response, "body", property(lambda _self: serialized()))

    debug: dict[str, object] = {}
    populate_fetch_debug(debug, response, "https://www.example.test/")

    assert serialized.call_count == 1
    assert debug["page_title"] == "Catalog page"
    excerpt = str(debug["html_excerpt"])
    assert len(excerpt) == 2000 and excerpt.endswith("...")
    assert excerpt == _reference_truncate(Response.html_content.fget(response), 2000)


def test_scrapling_response_debug_reads_document_instead_of_root_node_text():
    html = "<html><title>Verify you are human</title><h1>Security check</h1></html>"
    response = Response(
        url="https://example.com",
        text=html,
        body=html.encode(),
        status=200,
        reason="OK",
        encoding="utf-8",
        cookies={},
        headers={},
        request_headers={},
        method="GET",
        history=[],
    )
    debug: dict[str, object] = {}
    populate_fetch_debug(debug, response, response.url)
    assert debug["page_title"] == "Verify you are human"
    assert classify_page_signals(debug) == ErrorType.challenge_page


def test_building_a_response_keeps_no_reference_to_the_page_text() -> None:
    text = "<html><body><p>" + "Scope — 3-9x40 ® " * 200 + "</p></body></html>"
    references = sys.getrefcount(text)

    response = Response(
        url="https://www.example.test/c/1",
        text=text,
        body=text.encode(),
        status=200,
        reason="OK",
        cookies={},
        headers={},
        request_headers={},
        encoding="text/html; charset=utf-8",
        **PlayWrightFetcher._generate_parser_arguments(),
    )
    assert response.encoding == "utf-8"
    del response
    gc.collect()

    assert sys.getrefcount(text) == references
    assert ResponseEncoding.get_value("text/html", "plain") == "ISO-8859-1"
    assert ResponseEncoding.get_value(None) == "utf-8"
