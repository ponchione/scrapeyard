"""Browser fetch instrumentation and debug blob helpers."""

from __future__ import annotations

import hashlib
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from typing import Any, TypeVar, cast

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from rebrowser_playwright.async_api import TimeoutError as RebrowserPlaywrightTimeoutError
from scrapling import PlayWrightFetcher, StealthyFetcher
from scrapling.engines.constants import DEFAULT_DISABLED_RESOURCES
from scrapling.engines.toolbelt.custom import ResponseEncoding
from scrapling.engines.toolbelt.navigation import (
    async_intercept_route as scrapling_async_intercept_route,
)

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.common.traffic import url_hostname, url_site
from scrapeyard.config.schema import (
    BROWSER_FETCH_KWARGS,
    BrowserActionConfig,
    BrowserActionType,
    BrowserConfig,
    FetcherType,
    PaginationMode,
    SelectorType,
    SelectorValue,
    TargetConfig,
)
from scrapeyard.engine.browser_session import BrowserSession
from scrapeyard.engine.scrape_models import ClickPaginationSpec
from scrapeyard.engine.subrequest_filter import SubrequestFilter
from scrapeyard.engine.url_guard import (
    UnsafeURLError,
    URLResolutionError,
    assert_public_url,
    canonical_url_origin,
    redact_sensitive_mapping,
    redact_userinfo_in_text,
    redact_userinfo_in_url,
)
from scrapeyard.engine.url_verdicts import assert_public_url_in_run
from scrapeyard.storage.filesystem import (
    cleanup_safe_to_thread,
    ensure_directory,
    write_bytes_file,
)

logger = logging.getLogger(__name__)

_HTML_EXCERPT_CHARS = 2000
_EVENT_TEXT_CHARS = 300
_MAX_CONSOLE_MESSAGES = 20
_MAX_REQUEST_FAILURES = 20
_MAX_BLOCKED_REQUESTS = 20
_WHITESPACE_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_T = TypeVar("_T")
_DEFAULT_BROWSER_CONFIG = BrowserConfig()
_DEFAULT_BROWSER_SETTINGS: dict[str, Any] = redact_sensitive_mapping(
    _DEFAULT_BROWSER_CONFIG.model_dump(mode="json")
)


async def _await_with_budget(awaitable: Awaitable[_T], budget: RunBudget | None) -> _T:
    if budget is None:
        return await awaitable
    return await budget.wait_for(awaitable)


_BROWSER_BLOCK_RESOURCES: ContextVar[bool | None] = ContextVar(
    "scrapeyard_browser_block_resources",
    default=None,
)
_BROWSER_REQUIRE_RESOLVED_DNS: ContextVar[bool] = ContextVar(
    "scrapeyard_browser_require_resolved_dns",
    default=False,
)
_BROWSER_RUN_BUDGET: ContextVar[RunBudget | None] = ContextVar(
    "scrapeyard_browser_run_budget",
    default=None,
)
_BROWSER_BLOCKED_REQUESTS: ContextVar[list[dict[str, str]] | None] = ContextVar(
    "scrapeyard_browser_blocked_requests",
    default=None,
)
_BROWSER_TARGET_ORIGIN: ContextVar[tuple[str, str, int] | None] = ContextVar(
    "scrapeyard_browser_target_origin",
    default=None,
)
_BROWSER_ORIGIN_SCOPED_HEADERS: ContextVar[frozenset[str]] = ContextVar(
    "scrapeyard_browser_origin_scoped_headers",
    default=frozenset(),
)
_BROWSER_SUBREQUEST_FILTER: ContextVar[SubrequestFilter | None] = ContextVar(
    "scrapeyard_browser_subrequest_filter",
    default=None,
)


class BrowserPageActionError(RuntimeError):
    """Raised when Scrapling swallowed a configured browser action failure."""

    def __init__(self, message: str, *, debug: dict[str, Any]) -> None:
        self.debug = debug
        super().__init__(message)


class BrowserTransportTimeout(TimeoutError):
    """Local retryable boundary for browser navigation and wait timeouts."""

    def __init__(self, message: str, *, debug: dict[str, Any]) -> None:
        self.debug = debug
        super().__init__(message)


_BROWSER_TIMEOUT_ERRORS = (PlaywrightTimeoutError, RebrowserPlaywrightTimeoutError)


async def _request_header_mapping(
    request: Any,
    *,
    excluded: frozenset[str] = frozenset(),
) -> dict[str, str] | None:
    all_headers = getattr(request, "all_headers", None)
    if callable(all_headers):
        headers = all_headers()
        if inspect.isawaitable(headers):
            headers = await headers
    else:
        headers = getattr(request, "headers", None)
    if not hasattr(headers, "items"):
        return None
    return {
        name_str: str(value)
        for name, value in headers.items()
        if (name_str := str(name)).lower() not in excluded
    }


def _is_top_level_navigation(request: Any) -> bool:
    try:
        return bool(request.is_navigation_request()) and request.frame.parent_frame is None
    except Exception:
        # Service-worker requests have no frame; treat them as subrequests.
        return False


def _exception_text(exc: Exception) -> str:
    return redact_userinfo_in_text(str(exc)) or type(exc).__name__


def _bounded_append(items: list[dict[str, Any]], entry: dict[str, Any], *, limit: int) -> None:
    items.append(entry)
    if len(items) > limit:
        del items[: len(items) - limit]


def _record_blocked_request(request_url: str, kind: str) -> str:
    """Add a request the guard refused to the fetch's diagnostics; return its safe URL."""
    safe_request_url = truncate_text(redact_userinfo_in_url(request_url), _EVENT_TEXT_CHARS)
    blocked_requests = _BROWSER_BLOCKED_REQUESTS.get()
    if blocked_requests is not None:
        _bounded_append(
            blocked_requests,
            {"kind": kind, "url": safe_request_url},
            limit=_MAX_BLOCKED_REQUESTS,
        )
    return safe_request_url


async def _guarded_async_intercept_route(route: Any) -> None:
    """Scrapling route handler wrapper that blocks unsafe browser requests."""
    block_resources = _BROWSER_BLOCK_RESOURCES.get()
    request = route.request
    request_url = getattr(request, "url", "")
    resource_type = getattr(request, "resource_type", None)

    if block_resources and resource_type in DEFAULT_DISABLED_RESOURCES:
        logger.debug(
            'Blocking background resource "%s" of type "%s"',
            redact_userinfo_in_url(str(request_url)),
            resource_type,
        )
        await route.abort()
        return

    subrequest_filter = _BROWSER_SUBREQUEST_FILTER.get()
    if (
        subrequest_filter is not None
        and isinstance(request_url, str)
        and subrequest_filter.blocks(request_url)
        and not _is_top_level_navigation(request)
    ):
        logger.debug("Blocking configured subrequest to host %s", url_hostname(request_url))
        await route.abort()
        return

    if isinstance(request_url, str) and request_url:
        try:
            await assert_public_url_in_run(
                assert_public_url,
                request_url,
                run_budget=_BROWSER_RUN_BUDGET.get(),
                allow_unresolved=not _BROWSER_REQUIRE_RESOLVED_DNS.get(),
            )
        except URLResolutionError:
            # Never release an unvalidated request. For the document, failing
            # this browser attempt lets the outer RetryHandler retry transient
            # DNS. A subrequest is dropped on its own, as a non-public one is:
            # one dead host must not fail a page that otherwise loaded.
            if _is_top_level_navigation(request):
                await route.abort()
                raise
            safe_request_url = _record_blocked_request(request_url, "unresolved_request")
            logger.warning(
                "Dropped browser subrequest to an unresolvable host: %s",
                safe_request_url,
            )
            await route.abort()
            return
        except UnsafeURLError:
            safe_request_url = _record_blocked_request(request_url, "request")
            logger.warning(
                "Blocked browser request to non-public URL: %s",
                safe_request_url,
            )
            await route.abort()
            raise

    scoped_headers = _BROWSER_ORIGIN_SCOPED_HEADERS.get()
    if scoped_headers:
        target_origin = _BROWSER_TARGET_ORIGIN.get()
        request_origin = canonical_url_origin(request_url) if isinstance(request_url, str) else None
        if target_origin is None or request_origin != target_origin:
            filtered = await _request_header_mapping(request, excluded=scoped_headers)
            if filtered is None:
                await route.abort()
                raise UnsafeURLError(
                    "Browser could not safely remove target-origin headers from a "
                    "cross-origin request"
                )
            await route.continue_(headers=filtered)
            return

    if block_resources is None:
        await scrapling_async_intercept_route(route)
        return
    await route.continue_()


def _uncache_response_encoding() -> None:
    # Scrapling memoizes ResponseEncoding.get_value(content_type, text) in an
    # lru_cache(128) keyed by each page's full text, so the process kept the
    # last 128 pages alive after runs (hundreds of MB for large listings).
    # Distinct pages never hit that cache and the function is pure.
    get_value = ResponseEncoding.__dict__["get_value"].__func__
    cast(Any, ResponseEncoding).get_value = classmethod(getattr(get_value, "__wrapped__", get_value))


_uncache_response_encoding()


def _safe_text_attr(value: Any, attr: str) -> str | None:
    try:
        raw = getattr(value, attr, None)
    except Exception:
        return None
    if raw is None:
        return None
    if callable(raw):
        try:
            raw = raw()
        except Exception:
            return None
    text = truncate_text(redact_userinfo_in_text(coerce_to_text(raw)), _EVENT_TEXT_CHARS)
    return text or None


def _register_page_listener(
    page: Any,
    event: str,
    handler: Callable[[Any], None],
) -> None:
    if not hasattr(page, "on"):
        return
    try:
        page.on(event, handler)
    except Exception as exc:
        logger.debug(
            "Failed to register browser %s capture: %s: %s",
            event,
            type(exc).__name__,
            _exception_text(exc),
        )


def _register_console_capture(page: Any, capture: dict[str, Any]) -> None:
    def _on_console(message: Any) -> None:
        entry = {
            "type": _safe_text_attr(message, "type") or "unknown",
            "text": _safe_text_attr(message, "text") or "",
        }
        _bounded_append(capture["console_messages"], entry, limit=_MAX_CONSOLE_MESSAGES)

    _register_page_listener(page, "console", _on_console)


def _register_request_failure_capture(page: Any, capture: dict[str, Any]) -> None:
    def _on_request_failed(request: Any) -> None:
        failure: Any = None
        try:
            raw = getattr(request, "failure", None)
            failure = raw() if callable(raw) else raw
        except Exception:
            failure = None
        if isinstance(failure, str):
            error_text = truncate_text(redact_userinfo_in_text(failure), _EVENT_TEXT_CHARS)
        else:
            error_text = _safe_text_attr(failure, "error_text") or ""
        entry = {
            "url": _safe_text_attr(request, "url") or "",
            "method": _safe_text_attr(request, "method") or "unknown",
            "resource_type": _safe_text_attr(request, "resource_type") or "unknown",
            "error_text": error_text,
        }
        _bounded_append(capture["request_failures"], entry, limit=_MAX_REQUEST_FAILURES)

    _register_page_listener(page, "requestfailed", _on_request_failed)


def _default_browser_settings() -> dict[str, Any]:
    return {
        key: (
            list(value)
            if isinstance(value, list)
            else dict(value)
            if isinstance(value, dict)
            else value
        )
        for key, value in _DEFAULT_BROWSER_SETTINGS.items()
    }


def default_debug_blob(fetcher_type: FetcherType, target: TargetConfig, url: str) -> dict[str, Any]:
    browser_settings = (
        _default_browser_settings()
        if target.browser is None
        else redact_sensitive_mapping(target.browser.model_dump(mode="json"))
    )
    return {
        "fetcher": fetcher_type.value,
        "final_url": url,
        "page_title": None,
        "main_document_status": None,
        "item_selector_count": None,
        "selector_counts": {},
        "html_excerpt": None,
        "screenshot_path": None,
        "console_messages": [],
        "request_failures": [],
        "browser_settings": browser_settings,
    }


def target_browser_config(target: TargetConfig) -> BrowserConfig:
    return target.browser or _DEFAULT_BROWSER_CONFIG


def _selector_parts(selector: SelectorValue) -> tuple[str, str]:
    if isinstance(selector, str):
        return selector, SelectorType.css.value
    return selector.query, selector.type.value


def click_pagination_spec(target: TargetConfig) -> ClickPaginationSpec | None:
    """Return live-page click pagination instructions for a click-mode target."""
    pagination = target.pagination
    if pagination is None or pagination.mode is not PaginationMode.click:
        return None
    assert pagination.next is not None  # Enforced by PaginationConfig validation.
    next_query, next_type = _selector_parts(pagination.next)
    item_query: str | None = None
    item_type: str | None = None
    if target.item_selector is not None:
        item_query, item_type = _selector_parts(target.item_selector)
    return ClickPaginationSpec(
        next_query=next_query,
        next_type=next_type,
        item_query=item_query,
        item_type=item_type,
        max_pages=pagination.max_pages,
    )


@cache
def _supported_fetcher_kwargs(fetcher_type: FetcherType) -> frozenset[str]:
    fetcher_cls = {
        FetcherType.dynamic: PlayWrightFetcher,
        FetcherType.stealthy: StealthyFetcher,
    }.get(fetcher_type)
    if fetcher_cls is None:
        return frozenset()
    return frozenset(inspect.signature(fetcher_cls.async_fetch).parameters)


def browser_fetch_kwargs(
    target: TargetConfig, fetcher_type: FetcherType, *, proxy_url: str | None
) -> dict[str, Any]:
    """Build browser-specific fetch kwargs from target config, filtered to the fetcher signature."""
    browser = target_browser_config(target)
    supported_kwargs = _supported_fetcher_kwargs(fetcher_type)
    kwargs: dict[str, Any] = {}
    for mapping in BROWSER_FETCH_KWARGS:
        if mapping.kwarg_name not in supported_kwargs:
            continue
        value = getattr(browser, mapping.field_name)
        if mapping.should_send(value):
            kwargs[mapping.kwarg_name] = dict(value) if isinstance(value, dict) else value
    if proxy_url is not None and "proxy" in supported_kwargs:
        kwargs["proxy"] = proxy_url
    return kwargs


async def _click_selector(page: Any, selector: str, timeout_ms: int | None) -> None:
    locator = page.locator(selector)
    kwargs = {} if timeout_ms is None else {"timeout": timeout_ms}
    await locator.click(**kwargs)


async def _wait_for_selector(page: Any, selector: str, timeout_ms: int | None) -> None:
    kwargs = {} if timeout_ms is None else {"timeout": timeout_ms}
    wait_for_selector = getattr(page, "wait_for_selector", None)
    if callable(wait_for_selector):
        await wait_for_selector(selector, **kwargs)
        return
    locator = page.locator(selector)
    await locator.wait_for(**kwargs)


async def _scroll_once(page: Any, pixels: int) -> None:
    mouse = getattr(page, "mouse", None)
    wheel = getattr(mouse, "wheel", None)
    if callable(wheel):
        await wheel(0, pixels)
        return
    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        await evaluate("(distance) => window.scrollBy(0, distance)", pixels)
        return
    raise AttributeError("Page does not support mouse wheel or evaluate scrolling")


async def _run_post_action_waits(page: Any, action: BrowserActionConfig) -> None:
    if action.wait_for_selector:
        await _wait_for_selector(page, action.wait_for_selector, action.timeout_ms)
    if action.wait_ms is not None:
        await page.wait_for_timeout(action.wait_ms)


async def _run_browser_action(page: Any, action: BrowserActionConfig) -> None:
    if action.type == BrowserActionType.click:
        await _click_selector(page, action.selector or "", action.timeout_ms)
        await _run_post_action_waits(page, action)
        return
    if action.type == BrowserActionType.wait_for_selector:
        await _wait_for_selector(page, action.selector or "", action.timeout_ms)
        await _run_post_action_waits(page, action)
        return
    if action.type == BrowserActionType.wait_ms:
        await page.wait_for_timeout(action.wait_ms or 0)
        return
    if action.type == BrowserActionType.scroll:
        for _ in range(action.times):
            await _scroll_once(page, action.pixels)
            if action.wait_ms is not None:
                await page.wait_for_timeout(action.wait_ms)
        return
    if action.type == BrowserActionType.repeat_click:
        for _ in range(action.max_times):
            await _click_selector(page, action.selector or "", action.timeout_ms)
            await _run_post_action_waits(page, action)


async def run_browser_actions(
    page: Any,
    actions: list[BrowserActionConfig],
    budget: RunBudget | None = None,
) -> None:
    """Execute configured browser actions in order."""
    for action in actions:
        try:
            await _await_with_budget(_run_browser_action(page, action), budget)
        except BudgetExceeded:
            raise
        except Exception as exc:
            if not action.optional:
                raise
            logger.info(
                "Optional browser action did not complete: %s (%s: %s)",
                action.type.value,
                type(exc).__name__,
                _exception_text(exc),
            )


def coerce_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def truncate_text(value: str, limit: int = _HTML_EXCERPT_CHARS) -> str:
    """Collapse whitespace runs to one space, strip, and cut to *limit* characters.

    Collapsing a prefix yields a prefix of the collapsed whole, and stripping
    the whole removes at most its one trailing space. A prefix that keeps more
    than ``limit + 1`` characters therefore decides the result, so a large page
    is never normalized in full.
    """
    prefix_chars = 4 * limit
    while limit >= 3 and prefix_chars < len(value):
        normalized = _WHITESPACE_RE.sub(" ", value[:prefix_chars]).lstrip()
        if len(normalized) > limit + 1:
            return normalized[: limit - 3] + "..."
        prefix_chars *= 2
    normalized = _WHITESPACE_RE.sub(" ", value).strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3] + "..."


def response_text(page: Any) -> str:
    text = coerce_to_text(getattr(page, "body", None) or getattr(page, "text", None))
    if text:
        return text
    return coerce_to_text(page)


def response_title(page: Any, html: Callable[[], str] | None = None) -> str | None:
    value = getattr(page, "title", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    text = response_text(page) if html is None else html()
    match = _TITLE_RE.search(text)
    if match:
        return truncate_text(match.group(1), 300)
    return None


def _debug_limit_diagnostic(
    budget: RunBudget,
    *,
    artifact: str,
    requested: int,
    stored: int,
    action: str,
) -> dict[str, Any]:
    return {
        "limit_name": BudgetLimitName.browser_debug_bytes.value,
        "configured_limit": budget.max_browser_debug_bytes,
        "requested_amount": requested,
        "stored_amount": stored,
        "artifact": artifact,
        "action": action,
    }


async def _capture_html_excerpt(
    page: Any,
    capture: dict[str, Any],
    budget: RunBudget | None,
) -> None:
    # Diagnostics need only a prefix. Slice inside the browser so a huge DOM
    # cannot become a huge Python/driver message merely to retain 2,000 chars.
    content = await _await_with_budget(
        page.evaluate(
            "limit => document.documentElement ? document.documentElement.outerHTML.slice(0, limit) : ''",
            _HTML_EXCERPT_CHARS * 4,
        ),
        budget,
    )
    excerpt = truncate_text(content)
    payload = excerpt.encode("utf-8")
    capture["_html_excerpt_captured"] = True
    if budget is None:
        capture["html_excerpt"] = excerpt
        return

    granted = await budget.reserve_browser_debug_bytes(len(payload), allow_partial=True)
    if granted == len(payload):
        capture["html_excerpt"] = excerpt
        return

    capture.setdefault("debug_artifact_limits", []).append(
        _debug_limit_diagnostic(
            budget,
            artifact="html_excerpt",
            requested=len(payload),
            stored=granted,
            action="omitted" if granted == 0 else "truncated",
        )
    )
    capture["html_excerpt_omitted"] = granted == 0
    capture["html_excerpt"] = (
        payload[:granted].decode("utf-8", errors="ignore") or None if granted > 0 else None
    )


async def _capture_screenshot(
    page: Any,
    *,
    fetcher_type: FetcherType,
    artifacts_dir: str,
    capture: dict[str, Any],
    budget: RunBudget | None,
) -> None:
    screenshot = await _await_with_budget(page.screenshot(full_page=True), budget)
    if not isinstance(screenshot, (bytes, bytearray, memoryview)):
        capture["screenshot_path"] = None
        capture["screenshot_capture_error"] = {
            "reason": "browser API did not return screenshot bytes"
        }
        return

    payload = bytes(screenshot)
    granted = len(payload)
    if budget is not None:
        granted = await budget.reserve_browser_debug_bytes(len(payload))
        if granted == 0 and payload:
            capture["screenshot_path"] = None
            capture.setdefault("debug_artifact_limits", []).append(
                _debug_limit_diagnostic(
                    budget,
                    artifact="screenshot",
                    requested=len(payload),
                    stored=0,
                    action="omitted",
                )
            )
            return

    artifacts_path = Path(artifacts_dir)
    screenshot_path = artifacts_path / f"{fetcher_type.value}-main.png"
    try:
        await cleanup_safe_to_thread(ensure_directory, artifacts_path)
        replaced = await cleanup_safe_to_thread(_replace_bytes_file, screenshot_path, payload)
    except BaseException:
        if budget is not None and granted:
            await budget.release_browser_debug_bytes(granted)
        raise
    if budget is not None and replaced:
        # Later pages of a target overwrite its screenshot; the replaced file
        # was reserved in full and no longer occupies the debug budget.
        await budget.release_browser_debug_bytes(replaced)
    capture["screenshot_path"] = str(screenshot_path)


def _replace_bytes_file(path: Path, payload: bytes) -> int:
    """Write *payload* to *path* and return the size of the file it replaced."""
    try:
        replaced = path.stat().st_size
    except FileNotFoundError:
        replaced = 0
    write_bytes_file(path, payload)
    return replaced


async def capture_browser_state(
    page: Any,
    *,
    browser: Any,
    fetcher_type: FetcherType,
    artifacts_dir: str | None,
    capture: dict[str, Any],
    budget: RunBudget | None = None,
    register_listeners: bool = True,
) -> Any:
    capture.setdefault("console_messages", [])
    capture.setdefault("request_failures", [])
    if register_listeners:
        _register_console_capture(page, capture)
        _register_request_failure_capture(page, capture)
    if browser is not None and browser.click_selector:
        try:
            await _await_with_budget(
                _click_selector(page, browser.click_selector, browser.click_timeout_ms),
                budget,
            )
            if browser.click_wait_ms is not None:
                await _await_with_budget(page.wait_for_timeout(browser.click_wait_ms), budget)
        except BudgetExceeded:
            raise
        except Exception as exc:
            logger.info(
                "Optional browser click_selector did not resolve or click: "
                "query_sha256=%s (%s: %s)",
                hashlib.sha256(browser.click_selector.encode("utf-8")).hexdigest(),
                type(exc).__name__,
                _exception_text(exc),
            )
    if browser is not None and browser.actions:
        await run_browser_actions(page, browser.actions, budget=budget)
    capture["final_url"] = getattr(page, "url", None)
    if isinstance(capture["final_url"], str) and capture["final_url"]:
        await assert_public_url_in_run(
            assert_public_url,
            capture["final_url"],
            run_budget=budget,
            allow_unresolved=not _BROWSER_REQUIRE_RESOLVED_DNS.get(),
        )
    try:
        title = await _await_with_budget(page.title(), budget)
        capture["page_title"] = title or None
        capture["_page_title_captured"] = True
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.debug(
            "Failed to capture browser page title: %s: %s",
            type(exc).__name__,
            _exception_text(exc),
        )
        capture["page_title"] = None
    try:
        await _capture_html_excerpt(page, capture, budget)
    except BudgetExceeded:
        raise
    except Exception as exc:
        logger.debug(
            "Failed to capture browser HTML excerpt: %s: %s",
            type(exc).__name__,
            _exception_text(exc),
        )
        capture["html_excerpt"] = None
        capture["_html_excerpt_captured"] = True
    if artifacts_dir is not None:
        try:
            await _capture_screenshot(
                page,
                fetcher_type=fetcher_type,
                artifacts_dir=artifacts_dir,
                capture=capture,
                budget=budget,
            )
        except BudgetExceeded:
            raise
        except Exception as exc:
            logger.debug(
                "Failed to capture browser screenshot in %s: %s: %s",
                artifacts_dir,
                type(exc).__name__,
                _exception_text(exc),
            )
            capture["screenshot_path"] = None
    return page


def _fetch_accepts_kwarg(fetch_method: Any, name: str) -> bool:
    try:
        params = inspect.signature(fetch_method).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


async def fetch_browser_response(
    fetcher_cls: BrowserSession,
    url: str,
    target: TargetConfig,
    fetcher_type: FetcherType,
    call_kwargs: dict[str, Any],
    artifacts_dir: str | None,
    *,
    require_resolved_dns: bool = False,
    budget: RunBudget | None = None,
    response_observer: Callable[[], None] | None = None,
) -> tuple[Any, dict[str, Any]]:
    capture: dict[str, Any] = {}
    action_exc: BaseException | None = None
    attached_pages: list[Any] = []
    browser = target_browser_config(target)

    def _on_page(page: Any) -> None:
        capture.setdefault("console_messages", [])
        capture.setdefault("request_failures", [])
        _register_console_capture(page, capture)
        _register_request_failure_capture(page, capture)
        attached_pages.append(page)

    async def _page_action(page: Any) -> Any:
        nonlocal action_exc
        # Scrapling invokes this only after navigation has produced a page, so
        # availability is known even if local debug capture exhausts the run.
        if response_observer is not None:
            response_observer()
        try:
            return await capture_browser_state(
                page,
                browser=browser,
                fetcher_type=fetcher_type,
                artifacts_dir=artifacts_dir,
                capture=capture,
                budget=budget,
                register_listeners=not any(seen is page for seen in attached_pages),
            )
        except BudgetExceeded as exc:
            action_exc = exc
            raise
        except Exception as exc:
            message = truncate_text(_exception_text(exc), _EVENT_TEXT_CHARS)
            capture["page_action_error"] = {
                "exception_type": type(exc).__name__,
                "message": message,
            }
            if isinstance(exc, UnsafeURLError):
                action_exc = exc
                raise
            page_action_error = BrowserPageActionError(
                f"Browser page action failed: {message}",
                debug=capture,
            )
            action_exc = page_action_error
            raise page_action_error from exc

    call_kwargs["page_action"] = _page_action
    call_kwargs["disable_resources"] = True
    click_spec = click_pagination_spec(target)
    if click_spec is not None:
        call_kwargs["click_pagination"] = click_spec
    blocked_requests: list[dict[str, str]] = []
    guard_token = _BROWSER_BLOCK_RESOURCES.set(browser.disable_resources)
    dns_token = _BROWSER_REQUIRE_RESOLVED_DNS.set(require_resolved_dns)
    budget_token = _BROWSER_RUN_BUDGET.set(budget)
    blocked_token = _BROWSER_BLOCKED_REQUESTS.set(blocked_requests)
    origin_token = _BROWSER_TARGET_ORIGIN.set(canonical_url_origin(target.url))
    headers_token = _BROWSER_ORIGIN_SCOPED_HEADERS.set(
        frozenset(name.lower() for name in browser.extra_headers)
    )
    filter_token = _BROWSER_SUBREQUEST_FILTER.set(SubrequestFilter.for_target(browser, target.url))
    try:
        fetch_kwargs: dict[str, Any] = {
            "budget": budget,
            "site": url_site(target.url),
        }
        if _fetch_accepts_kwarg(fetcher_cls.fetch, "on_page"):
            fetch_kwargs["on_page"] = _on_page
        if _fetch_accepts_kwarg(fetcher_cls.fetch, "allow_unresolved_dns"):
            fetch_kwargs["allow_unresolved_dns"] = not require_resolved_dns
        fetch = fetcher_cls.fetch(
            url, call_kwargs, _guarded_async_intercept_route, **fetch_kwargs,
        )
        try:
            response = await fetch if budget is None else await budget.wait_for_owned(fetch)
        except _BROWSER_TIMEOUT_ERRORS as exc:
            capture.pop("_html_excerpt_captured", None)
            capture.pop("_page_title_captured", None)
            original_debug = getattr(exc, "debug", None)
            timeout_debug = dict(original_debug) if isinstance(original_debug, dict) else {}
            timeout_debug.update(capture)
            if blocked_requests:
                timeout_debug["blocked_requests"] = blocked_requests
            raise BrowserTransportTimeout(str(exc), debug=timeout_debug) from exc
        except Exception as exc:
            captured_action_exc = action_exc
            capture.pop("_html_excerpt_captured", None)
            capture.pop("_page_title_captured", None)
            if blocked_requests:
                capture["blocked_requests"] = blocked_requests
            if blocked_requests or (isinstance(exc, UnsafeURLError) and captured_action_exc is exc):
                try:
                    cast(Any, exc).debug = capture
                except Exception as attach_exc:
                    logger.debug(
                        "Could not attach browser diagnostics to %s: %s",
                        type(exc).__name__,
                        type(attach_exc).__name__,
                    )
            raise
    finally:
        _BROWSER_SUBREQUEST_FILTER.reset(filter_token)
        _BROWSER_RUN_BUDGET.reset(budget_token)
        _BROWSER_ORIGIN_SCOPED_HEADERS.reset(headers_token)
        _BROWSER_TARGET_ORIGIN.reset(origin_token)
        _BROWSER_BLOCKED_REQUESTS.reset(blocked_token)
        _BROWSER_REQUIRE_RESOLVED_DNS.reset(dns_token)
        _BROWSER_BLOCK_RESOURCES.reset(guard_token)
    if blocked_requests:
        capture["blocked_requests"] = blocked_requests
    if action_exc is not None:
        capture.pop("_html_excerpt_captured", None)
        capture.pop("_page_title_captured", None)
        if isinstance(action_exc, UnsafeURLError):
            cast(Any, action_exc).debug = capture
        raise action_exc
    return response, capture


def fetch_debug_needs_response_text(debug: dict[str, Any]) -> bool:
    """Whether ``populate_fetch_debug`` may need to serialize the response DOM."""
    needs_title = not debug.get("_page_title_captured") and not debug.get("page_title")
    needs_excerpt = (
        not debug.get("_html_excerpt_captured")
        and not debug.get("html_excerpt_omitted")
        and not debug.get("html_excerpt")
    )
    return needs_title or needs_excerpt


def populate_fetch_debug(debug: dict[str, Any], response: Any, url: str) -> str | None:
    debug["main_document_status"] = getattr(response, "status", None)
    response_url = getattr(response, "url", None)
    if not isinstance(response_url, str) or not response_url:
        response_url = None
    debug["final_url"] = response_url or debug.get("final_url") or url
    # Parsed pages serialize their whole document for each text access.
    html: list[str] = []

    def page_html() -> str:
        if not html:
            html.append(response_text(response))
        return html[0]

    title_captured = bool(debug.pop("_page_title_captured", False))
    if not title_captured:
        debug["page_title"] = debug.get("page_title") or response_title(response, page_html)
    excerpt_captured = bool(debug.pop("_html_excerpt_captured", False))
    if not excerpt_captured and not debug.get("html_excerpt_omitted"):
        debug["html_excerpt"] = debug.get("html_excerpt") or (
            truncate_text(page_html()) or None
        )
    return html[0] if html else None
