"""Scrapling-based scraping engine — fetches URLs, applies selectors, handles pagination."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from scrapling import Fetcher, PlayWrightFetcher, StealthyFetcher
from scrapling.engines.toolbelt.custom import StatusText

from scrapeyard.common.async_tools import await_cleanup
from scrapeyard.common.budgets import BudgetExceeded, RunBudget
from scrapeyard.common.json_encoding import compact_json_size
from scrapeyard.common.run_threads import run_thread_work
from scrapeyard.common.settings import get_settings
from scrapeyard.common.traffic import url_site
from scrapeyard.config.schema import (
    FetcherType,
    PageCacheMode,
    PaginationMode,
    RetryConfig,
    TargetConfig,
)
from scrapeyard.engine.adaptive_diagnostics import log_adaptive_selector_gap
from scrapeyard.engine.basic_fetch import (
    RECEIVED_BYTES_ATTRIBUTE,
    BasicSession,
    fetch_streaming_response as fetch_basic_response,
)
from scrapeyard.engine.browser_debug import (
    browser_fetch_kwargs,
    default_debug_blob,
    fetch_browser_response,
    fetch_debug_needs_response_text,
    populate_fetch_debug,
)
from scrapeyard.engine.browser_pool import current_browser_pool
from scrapeyard.engine.browser_session import BrowserSession
from scrapeyard.engine.detection import enrich_item_detection
from scrapeyard.engine.domain_guard import admit_page
from scrapeyard.engine.fetch_classifier import (
    ACCESS_DENIAL_TYPES,
    classify_fetch_exception,
    classify_page_signals,
    classify_rendered_outcome,
    page_shows_expected_content,
)
from scrapeyard.engine.page_cache import (
    CachedPage,
    PageCache,
    PageCacheMiss,
    current_page_cache,
    earliest_recorded_at,
)
from scrapeyard.engine.pagination import paginate_target
from scrapeyard.engine.proxy import ALLOWED_PROXY_SCHEMES
from scrapeyard.engine.rate_limiter import DomainRateLimiter
from scrapeyard.engine.resilience import RetryableError, RetryHandler
from scrapeyard.engine.scrape_models import (
    CLICK_PAGINATION_ATTRIBUTE,
    ClickPaginationResult,
    ClickSnapshot,
    FetchError as FetchError,
    FetchOutcome as FetchOutcome,
    TargetResult as TargetResult,
    TargetStatus as TargetStatus,
    build_html_response,
    drop_self_reference,
    utf8_byte_length,
)
from scrapeyard.engine.selectors import (
    SelectorExecutionError,
    TransformCache,
    XPathCache,
    count_selector_matches_strict,
    extract_selector_value_strict,
    extract_selectors_strict,
    is_adaptive_scope,
    precompute_selector_key_sizes,
    select_items_strict,
)
from scrapeyard.engine.url_guard import (
    assert_public_url,
    redact_userinfo_in_text,
    resolve_public_url,
    url_host_label,
)
from scrapeyard.engine.url_verdicts import assert_public_url_in_run, resolve_public_url_in_run
from scrapeyard.models.job import ErrorType
from scrapeyard.queue.cancellation import (
    CancellationCheckpoint,
    cancellation_checkpoint,
)
from scrapeyard.storage.types import RunOwnershipError

_BASIC_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_BASIC_REDIRECTS = 10
_FETCHER_CLASSES: dict[FetcherType, Any] = {
    FetcherType.basic: Fetcher,
    FetcherType.stealthy: StealthyFetcher,
    FetcherType.dynamic: PlayWrightFetcher,
}
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScrapeContext:
    fetcher_cls: Any
    retry_handler: RetryHandler
    retryable_status: set[int]
    adaptive_dir: str
    budget: RunBudget | None
    cancellation_guard: CancellationCheckpoint | None
    response_observer: Callable[[], None] | None
    rate_limiter: DomainRateLimiter | None
    domain_rate_limit: float
    transform_cache: TransformCache = field(default_factory=dict)
    xpath_cache: XPathCache = field(default_factory=dict)


def _extract_page_data(
    page: Any,
    target: TargetConfig,
    *,
    budget: RunBudget | None = None,
    transform_cache: TransformCache | None = None,
    xpath_cache: XPathCache | None = None,
    items: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Extract records and enrich with pricing visibility and stock status detection."""
    resolved_transform_cache = transform_cache if transform_cache is not None else {}
    resolved_xpath_cache = xpath_cache if xpath_cache is not None else {}
    if items is None:
        items = (
            select_items_strict(
                page,
                target.item_selector,
                xpath_cache=resolved_xpath_cache,
            )
            if target.item_selector is not None
            else [page]
        )

    if budget is not None:
        budget.reserve_extracted_records(len(items))

    serialized_key_sizes = (
        precompute_selector_key_sizes(target.selectors)
        if budget is not None and items
        else None
    )
    if target.item_selector is not None and items and is_adaptive_scope(page):
        extracted: list[tuple[dict[str, Any], int]] = []
        unmatched_fields = set(target.selectors)
        for element in items:
            reserved_bytes = 0

            def reserve_direct_bytes(amount: int) -> None:
                nonlocal reserved_bytes
                if budget is not None:
                    budget.reserve_estimated_result_bytes(amount)
                    reserved_bytes += amount

            item_data = extract_selectors_strict(
                element,
                target.selectors,
                reserve_output_bytes=reserve_direct_bytes if budget is not None else None,
                transform_cache=resolved_transform_cache,
                xpath_cache=resolved_xpath_cache,
                serialized_key_sizes=serialized_key_sizes,
                adaptive_save=True,
                adaptive_relocate=False,
            )
            if unmatched_fields:
                unmatched_fields = {
                    name for name in unmatched_fields if item_data.get(name) is None
                }
            extracted.append((item_data, reserved_bytes))

        if unmatched_fields:
            relocate_selectors = {
                name: selector
                for name, selector in target.selectors.items()
                if name in unmatched_fields
            }
            for index, (element, (item_data, reserved_bytes)) in enumerate(
                zip(items, extracted, strict=True)
            ):
                relocated_reserved = reserved_bytes

                def reserve_relocated_bytes(amount: int) -> None:
                    nonlocal relocated_reserved
                    if budget is not None:
                        budget.reserve_estimated_result_bytes(amount)
                        relocated_reserved += amount

                for name, selector in relocate_selectors.items():
                    item_data[name] = extract_selector_value_strict(
                        element,
                        selector,
                        field_name=name,
                        reserve_output_bytes=(
                            reserve_relocated_bytes if budget is not None else None
                        ),
                        transform_cache=resolved_transform_cache,
                        xpath_cache=resolved_xpath_cache,
                        adaptive_save=False,
                        adaptive_relocate=True,
                    )
                extracted[index] = (item_data, relocated_reserved)

        data: list[dict[str, Any]] = []
        for element, (item_data, reserved_bytes) in zip(items, extracted, strict=True):
            enrich_item_detection(
                item_data,
                element,
                target.map_detection,
                target.stock_detection,
                budget=budget,
                xpath_cache=resolved_xpath_cache,
            )
            if budget is not None:
                finalized_size = compact_json_size(item_data)
                budget.reserve_estimated_result_bytes(
                    max(0, finalized_size - reserved_bytes) + 1
                )
            data.append(item_data)
        return data

    data = []
    for element in items:
        reserved_bytes = 0

        def reserve_output_bytes(amount: int) -> None:
            nonlocal reserved_bytes
            if budget is not None:
                budget.reserve_estimated_result_bytes(amount)
                reserved_bytes += amount

        item_data = extract_selectors_strict(
            element,
            target.selectors,
            reserve_output_bytes=reserve_output_bytes if budget is not None else None,
            transform_cache=resolved_transform_cache,
            xpath_cache=resolved_xpath_cache,
            serialized_key_sizes=serialized_key_sizes,
        )
        enrich_item_detection(
            item_data,
            element,
            target.map_detection,
            target.stock_detection,
            budget=budget,
            xpath_cache=resolved_xpath_cache,
        )
        if budget is not None:
            finalized_size = compact_json_size(item_data)
            # One conservative byte covers the record's array separator.
            # Selector extraction already reserved the base dictionary, so
            # only reserve enrichment growth beyond that representation.
            budget.reserve_estimated_result_bytes(
                max(0, finalized_size - reserved_bytes) + 1
            )
        data.append(item_data)
    return data


def _adaptive_fetch_kwargs(
    target: TargetConfig,
    *,
    adaptive: bool,
    adaptive_dir: str,
) -> dict[str, Any]:
    """Return parser kwargs for Scrapling adaptive matching."""
    if not adaptive:
        return {}
    scheme = urlsplit(target.url).scheme or "https"
    adaptive_domain = (
        target.adaptive_domain.strip().lower()
        if target.adaptive_domain
        else url_host_label(target.url)
    )
    return {
        "custom_config": {
            "auto_match": True,
            "storage_args": {
                "storage_file": str(Path(adaptive_dir) / "scrapling.db"),
                "url": f"{scheme}://{adaptive_domain}/",
            },
        },
    }


def _response_header(response: Any, name: str) -> str | None:
    headers = getattr(response, "headers", None) or {}
    if not hasattr(headers, "items"):
        return None
    lowered = name.lower()
    if lowered in headers:
        return str(headers[lowered])
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return None


async def _fetch_basic_with_safe_redirects(
    fetcher_cls: Any,
    url: str,
    call_kwargs: dict[str, Any],
    debug: dict[str, Any],
    *,
    require_resolved_dns: bool = False,
    budget: RunBudget | None = None,
    cancellation_guard: CancellationCheckpoint | None = None,
    response_observer: Callable[[], None] | None = None,
    rate_limiter: DomainRateLimiter | None = None,
    domain_rate_limit: float = 0,
    site: str | None = None,
) -> Any:
    """Follow basic-fetch redirects only after validating each destination."""
    current_url = url
    redirects: list[str] = []
    cookie_jar = fetcher_cls.cookies if isinstance(fetcher_cls, BasicSession) else httpx.Cookies()
    call_kwargs["follow_redirects"] = False
    for _ in range(_MAX_BASIC_REDIRECTS + 1):
        request_url = current_url
        request_kwargs = dict(call_kwargs)
        if request_kwargs.get("proxy") is None:
            resolved = await resolve_public_url_in_run(
                resolve_public_url,
                current_url,
                run_budget=budget,
            )
            request_url = resolved.connect_url
            headers = dict(request_kwargs.get("headers") or {})
            headers["Host"] = resolved.host_header
            request_kwargs["headers"] = headers
            extensions = dict(request_kwargs.get("extensions") or {})
            extensions["sni_hostname"] = resolved.sni_hostname
            request_kwargs["extensions"] = extensions
        else:
            await _assert_fetch_url(
                current_url,
                require_resolved_dns=require_resolved_dns,
                budget=budget,
            )
        await _acquire_request_rate_limit(
            current_url,
            rate_limiter=rate_limiter,
            min_interval=domain_rate_limit,
            budget=budget,
            cancellation_guard=cancellation_guard,
        )
        if budget is not None:
            await budget.reserve_requests()
            budget.traffic.request(current_url, site, "document")
        request_kwargs["cookie_jar"] = cookie_jar
        request_kwargs["cookie_url"] = current_url
        request_kwargs["header_url"] = current_url
        response = await fetch_basic_response(
            fetcher_cls,
            request_url,
            request_kwargs,
            budget=budget,
        )
        drop_self_reference(response)
        if response_observer is not None:
            response_observer()
        if request_url != current_url:
            # Parsing, redirect joining, and public diagnostics use the logical
            # URL, never the implementation-only pinned IP URL.
            response.url = current_url
        await cancellation_checkpoint(
            cancellation_guard,
            "after_fetch",
        )
        if budget is not None:
            # The streaming transport has already counted the body against
            # the run's fetched-byte budget.
            received = getattr(response, RECEIVED_BYTES_ATTRIBUTE, None)
            if isinstance(received, int):
                budget.traffic.received(current_url, site, received, "document")
        if getattr(response, "status", None) not in _BASIC_REDIRECT_STATUSES:
            return response
        location = _response_header(response, "location")
        if not location:
            return response
        response_url = getattr(response, "url", None)
        base_url = response_url if isinstance(response_url, str) and response_url else current_url
        current_url = urljoin(base_url, location)
        redirects.append(current_url)
        debug.setdefault("redirects", redirects)
    raise FetchError(310, debug=debug)


async def _assert_fetch_url(
    url: str,
    *,
    require_resolved_dns: bool,
    budget: RunBudget | None,
) -> None:
    await assert_public_url_in_run(
        assert_public_url,
        url,
        run_budget=budget,
        allow_unresolved=not require_resolved_dns,
    )


async def _assert_connection_endpoint(
    url: str,
    *,
    allowed_schemes: tuple[str, ...],
    budget: RunBudget | None,
) -> None:
    """Check a remote transport endpoint before it is used; it must resolve."""

    await assert_public_url_in_run(
        assert_public_url,
        url,
        run_budget=budget,
        allowed_schemes=allowed_schemes,
        allow_unresolved=False,
    )


async def _acquire_request_rate_limit(
    url: str,
    *,
    rate_limiter: DomainRateLimiter | None,
    min_interval: float,
    budget: RunBudget | None,
    cancellation_guard: CancellationCheckpoint | None,
) -> None:
    """Throttle one top-level network attempt at its actual request boundary."""

    if rate_limiter is None:
        return
    await cancellation_checkpoint(cancellation_guard, "before_rate_limit_wait")
    acquire = rate_limiter.acquire(url_host_label(url), min_interval)
    if budget is None:
        await acquire
    else:
        await budget.wait_for(acquire)
    await cancellation_checkpoint(cancellation_guard, "after_rate_limit_wait")


def _requires_verified_dns(target: TargetConfig, fetcher_type: FetcherType, proxy_url: str | None) -> bool:
    if proxy_url is not None:
        return True
    return bool(
        fetcher_type == FetcherType.dynamic
        and target.browser is not None
        and target.browser.cdp_url is not None
    )


def _count_selector_debug(
    page: Any,
    target: TargetConfig,
    items: list[Any] | None = None,
    *,
    xpath_cache: XPathCache | None = None,
) -> dict[str, Any]:
    item_selector_count = None
    selector_counts: dict[str, int] = {}
    cache = xpath_cache if xpath_cache is not None else {}
    if target.item_selector is not None:
        if items is None:
            items = select_items_strict(
                page,
                target.item_selector,
                xpath_cache=cache,
                adaptive_save=False,
                adaptive_relocate=False,
            )
        item_selector_count = len(items)
    # A promotion tile can come before the first real item, so count in the
    # first item that shows any field.
    for scope in items or [page]:
        selector_counts = {
            name: count_selector_matches_strict(
                scope,
                selector,
                field_name=name,
                xpath_cache=cache,
            )
            for name, selector in target.selectors.items()
        }
        if any(selector_counts.values()):
            break
    return {
        "item_selector_count": item_selector_count,
        "selector_counts": selector_counts,
    }


def _selector_debug(page: Any, target: TargetConfig) -> dict[str, Any]:
    return _count_selector_debug(page, target)


_ORIG_SELECTOR_DEBUG = _selector_debug
_ORIG_EXTRACT_PAGE_DATA = _extract_page_data


def _extract_first_page(
    page: Any,
    target: TargetConfig,
    *,
    budget: RunBudget | None,
    adaptive: bool,
    need_selector_debug: bool,
    transform_cache: TransformCache,
    xpath_cache: XPathCache,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    selector_debug: dict[str, Any] | None = None
    if (
        need_selector_debug
        and _selector_debug is _ORIG_SELECTOR_DEBUG
        and _extract_page_data is _ORIG_EXTRACT_PAGE_DATA
    ):
        items = (
            select_items_strict(
                page,
                target.item_selector,
                xpath_cache=xpath_cache,
                adaptive_save=True,
                adaptive_relocate=False,
            )
            if target.item_selector is not None
            else None
        )
        selector_debug = _count_selector_debug(page, target, items, xpath_cache=xpath_cache)
        extracted_items = (
            None if (items is not None and not items and is_adaptive_scope(page)) else items
        )
        page_data = _extract_page_data(
            page,
            target,
            budget=budget,
            transform_cache=transform_cache,
            xpath_cache=xpath_cache,
            items=extracted_items,
        )
    else:
        if need_selector_debug:
            selector_debug = _selector_debug(page, target)
        page_data = _extract_page_data(
            page,
            target,
            budget=budget,
            transform_cache=transform_cache,
            xpath_cache=xpath_cache,
        )
    if adaptive:
        log_adaptive_selector_gap(target, page_data)
    return selector_debug, page_data


async def _populate_fetch_debug(
    debug: dict[str, Any],
    response: Any,
    url: str,
    *,
    budget: RunBudget | None,
) -> str | None:
    if fetch_debug_needs_response_text(debug):
        return await run_thread_work(
            populate_fetch_debug,
            debug,
            response,
            url,
            run_budget=budget,
        )
    return populate_fetch_debug(debug, response, url)


def _replay_parser_arguments(
    target: TargetConfig,
    *,
    adaptive: bool,
    adaptive_dir: str,
) -> dict[str, Any]:
    parser_arguments = dict(_FETCHER_CLASSES[target.fetcher]._generate_parser_arguments())
    custom_config = _adaptive_fetch_kwargs(
        target, adaptive=adaptive, adaptive_dir=adaptive_dir,
    ).get("custom_config") or {}
    parser_arguments.update(custom_config)
    return parser_arguments


def _replayed_response_kwargs(
    cached: CachedPage,
    parser_arguments: dict[str, Any],
) -> dict[str, Any]:
    return {
        "url": cached.final_url,
        "status": cached.status,
        "reason": StatusText.get(cached.status) or "",
        "cookies": {},
        "headers": {"content-type": cached.content_type},
        "request_headers": {},
        "encoding": "",
        **parser_arguments,
    }


async def _replayed_response(
    cached: CachedPage,
    parser_arguments: dict[str, Any],
    budget: RunBudget | None,
) -> Any:
    if budget is not None:
        byte_len = (
            len(cached.html)
            if cached.html.isascii()
            else int(await run_thread_work(utf8_byte_length, cached.html, run_budget=budget))
        )
        await budget.consume_fetched_bytes(byte_len)
    return await run_thread_work(
        build_html_response,
        cached.html,
        _replayed_response_kwargs(cached, parser_arguments),
        run_budget=budget,
    )


def _load_replayed_click_snapshot(
    cache: PageCache,
    url: str,
    fetcher: str,
    click_index: int,
    parser_arguments: dict[str, Any],
) -> tuple[ClickSnapshot, int, str | None] | None:
    snapshot = cache.load(url, fetcher, click_index=click_index)
    if snapshot is None:
        return None
    return (
        ClickSnapshot.capture(
            snapshot.html,
            _replayed_response_kwargs(snapshot, parser_arguments),
        ),
        utf8_byte_length(snapshot.html),
        snapshot.recorded_at,
    )


async def _replay_cached_page(
    cache: PageCache,
    url: str,
    target: TargetConfig,
    fetcher_type: FetcherType,
    *,
    adaptive: bool,
    adaptive_dir: str,
    budget: RunBudget | None,
) -> FetchOutcome:
    """Serve a recorded page (and click snapshots) without any network access."""
    cached = await run_thread_work(cache.load, url, fetcher_type.value, run_budget=budget)
    if cached is None:
        raise PageCacheMiss(url)
    parser_arguments = _replay_parser_arguments(target, adaptive=adaptive, adaptive_dir=adaptive_dir)
    response = await _replayed_response(cached, parser_arguments, budget)
    recorded_at: str | None = cached.recorded_at
    if (
        cached.click_pagination is not None
        and target.pagination is not None
        and target.pagination.mode is PaginationMode.click
    ):
        snapshots: list[ClickSnapshot] = []
        recorded_pages = max(0, int(cached.click_pagination.get("pages") or 0))
        max_follow_on = max(0, target.pagination.max_pages - 1)
        stop_reason = str(cached.click_pagination.get("stop_reason") or "unknown")
        stop_detail: str | None = None
        for index in range(1, min(recorded_pages, max_follow_on) + 1):
            loaded = await run_thread_work(
                _load_replayed_click_snapshot,
                cache,
                url,
                fetcher_type.value,
                index,
                parser_arguments,
                run_budget=budget,
            )
            if loaded is None:
                stop_reason = "cache_miss"
                stop_detail = str(PageCacheMiss(url, click_index=index))
                break
            snapshot, byte_length, snap_recorded_at = loaded
            recorded_at = earliest_recorded_at(recorded_at, snap_recorded_at)
            if budget is not None:
                await budget.consume_fetched_bytes(byte_length)
            snapshots.append(snapshot)
        if stop_reason != "cache_miss" and recorded_pages > max_follow_on:
            stop_reason = "max_pages"
        setattr(
            response,
            CLICK_PAGINATION_ATTRIBUTE,
            ClickPaginationResult(pages=snapshots, stop_reason=stop_reason, stop_detail=stop_detail),
        )
    debug = default_debug_blob(fetcher_type, target, url)
    await _populate_fetch_debug(debug, response, url, budget=budget)
    debug["page_cache"] = {"mode": PageCacheMode.replay.value, "recorded_at": recorded_at}
    return FetchOutcome(page=response, debug=debug)


def _response_html(response: Any) -> str:
    html = getattr(response, "html_content", None)
    if isinstance(html, str) and html:
        return str(html)
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return bytes(body).decode("utf-8", errors="replace")
    return str(body or "")


def _record_fetched_page(
    cache: PageCache,
    url: str,
    fetcher_type: FetcherType,
    response: Any,
    final_url: str,
    *,
    materialized_html: str | None = None,
) -> bool:
    """Store one successful page and any click-pagination snapshots it carries.

    Returns False at the first page the cache refuses because it holds a
    resolved deployment secret; the pages after it are not stored either.
    """
    click_meta: dict[str, Any] | None = None
    click_result = getattr(response, CLICK_PAGINATION_ATTRIBUTE, None)
    if isinstance(click_result, ClickPaginationResult):
        # Snapshots first, so a recorded first page never names missing snapshots.
        for index, captured in enumerate(click_result.pages, start=1):
            # Parse to store the same serialized HTML as the first page.
            with captured.parsed() as snapshot:
                snapshot_url = getattr(snapshot, "url", None)
                if not cache.store(
                    url,
                    fetcher_type.value,
                    html=_response_html(snapshot),
                    final_url=snapshot_url if isinstance(snapshot_url, str) and snapshot_url else final_url,
                    status=int(getattr(snapshot, "status", None) or 200),
                    content_type=_response_header(snapshot, "content-type") or "text/html",
                    click_index=index,
                ):
                    return False
        click_meta = {"pages": len(click_result.pages), "stop_reason": click_result.stop_reason}
    page_html = materialized_html if materialized_html is not None else _response_html(response)
    return cache.store(
        url,
        fetcher_type.value,
        html=page_html,
        final_url=final_url,
        status=int(getattr(response, "status", None) or 200),
        content_type=_response_header(response, "content-type") or "text/html",
        click_pagination=click_meta,
    )


async def _fetch_page(
    fetcher_cls: Any,
    url: str,
    target: TargetConfig,
    fetcher_type: FetcherType,
    adaptive: bool,
    retryable_status: set[int],
    adaptive_dir: str,
    proxy_url: str | None = None,
    artifacts_dir: str | None = None,
    budget: RunBudget | None = None,
    cancellation_guard: CancellationCheckpoint | None = None,
    response_observer: Callable[[], None] | None = None,
    rate_limiter: DomainRateLimiter | None = None,
    domain_rate_limit: float = 0,
) -> FetchOutcome:
    """Fetch a single page using the appropriate Scrapling method."""
    response_observed = False

    def observe_response_once() -> None:
        nonlocal response_observed
        if response_observed:
            return
        response_observed = True
        if response_observer is not None:
            response_observer()

    page_cache = current_page_cache(url)
    if page_cache is not None and page_cache.mode is PageCacheMode.replay:
        return await _replay_cached_page(
            page_cache,
            url,
            target,
            fetcher_type,
            adaptive=adaptive,
            adaptive_dir=adaptive_dir,
            budget=budget,
        )
    # Counts every top-level attempt (retries and pagination included) before
    # any request, and refuses hosts over budget or cooling down after a denial.
    await admit_page(url)

    call_kwargs = _adaptive_fetch_kwargs(target, adaptive=adaptive, adaptive_dir=adaptive_dir)
    debug = default_debug_blob(fetcher_type, target, url)
    require_resolved_dns = _requires_verified_dns(target, fetcher_type, proxy_url)
    if proxy_url is not None:
        await _assert_connection_endpoint(
            proxy_url,
            allowed_schemes=ALLOWED_PROXY_SCHEMES,
            budget=budget,
        )
    if target.browser is not None and target.browser.cdp_url is not None:
        await _assert_connection_endpoint(
            target.browser.cdp_url,
            allowed_schemes=("http", "https", "ws", "wss"),
            budget=budget,
        )

    if fetcher_type == FetcherType.basic:
        fetch_timeout = get_settings().basic_fetch_timeout_seconds
        if budget is not None:
            budget.check_deadline()
            fetch_timeout = min(fetch_timeout, max(budget.remaining_seconds, 0.001))
        call_kwargs.setdefault("timeout", fetch_timeout)
        if proxy_url is not None:
            call_kwargs["proxy"] = proxy_url
        response = await _fetch_basic_with_safe_redirects(
            fetcher_cls,
            url,
            call_kwargs,
            debug,
            require_resolved_dns=require_resolved_dns,
            budget=budget,
            cancellation_guard=cancellation_guard,
            response_observer=observe_response_once,
            rate_limiter=rate_limiter,
            domain_rate_limit=domain_rate_limit,
            site=url_site(target.url),
        )
    else:
        await _assert_fetch_url(
            url,
            require_resolved_dns=require_resolved_dns,
            budget=budget,
        )
        call_kwargs.update(browser_fetch_kwargs(target, fetcher_type, proxy_url=proxy_url))
        await _acquire_request_rate_limit(
            url,
            rate_limiter=rate_limiter,
            min_interval=domain_rate_limit,
            budget=budget,
            cancellation_guard=cancellation_guard,
        )
        response, capture = await fetch_browser_response(
            fetcher_cls,
            url,
            target,
            fetcher_type,
            call_kwargs,
            artifacts_dir,
            require_resolved_dns=require_resolved_dns,
            budget=budget,
            response_observer=observe_response_once,
        )
        observe_response_once()
        await cancellation_checkpoint(
            cancellation_guard,
            "after_fetch",
        )
        debug.update(capture)

    drop_self_reference(response)
    materialized_html = await _populate_fetch_debug(debug, response, url, budget=budget)
    await _assert_fetch_url(
        debug["final_url"],
        require_resolved_dns=require_resolved_dns,
        budget=budget,
    )
    if response.status and response.status >= 400:
        if response.status in retryable_status:
            raise RetryableError(response.status, debug=debug)
        raise FetchError(response.status, debug=debug)
    # Check every fetched page before pagination or empty-result retries. A
    # normal catalogue can contain account/consent text alongside valid cards.
    if classify_page_signals(debug) in ACCESS_DENIAL_TYPES:
        counts = await run_thread_work(_selector_debug, response, target, run_budget=budget)
        if not page_shows_expected_content(counts):
            debug.update(counts)
            raise FetchError(response.status, debug=debug)
        debug.update(counts)
        debug["_selector_debug_computed"] = True
    if page_cache is not None and page_cache.mode is PageCacheMode.record:
        debug["page_cache"] = {"mode": PageCacheMode.record.value}
        try:
            stored = await run_thread_work(
                _record_fetched_page,
                page_cache,
                url,
                fetcher_type,
                response,
                str(debug.get("final_url") or url),
                materialized_html=materialized_html,
                run_budget=budget,
            )
        except (OSError, UnicodeError) as exc:
            # The page was fetched. A cache the service cannot write (full,
            # read-only, another owner's) is not the site's failure: it must
            # neither fail the target as network_error nor trip the host's
            # circuit breaker.
            logger.warning(
                "Page cache could not record a page host=%s error_type=%s",
                url_host_label(url),
                type(exc).__name__,
            )
            stored = False
        else:
            if not stored:
                logger.warning(
                    "Page cache did not record a page that holds a deployment secret host=%s",
                    url_host_label(url),
                )
        if not stored:
            debug["page_cache"]["stored"] = False
    return FetchOutcome(page=response, debug=debug)


async def _fetch_target_page(
    retry_handler: RetryHandler,
    fetcher_cls: Any,
    url: str,
    target: TargetConfig,
    adaptive: bool,
    retryable_status: set[int],
    adaptive_dir: str,
    proxy_url: str | None,
    artifacts_dir: str | None,
    budget: RunBudget | None = None,
    cancellation_guard: CancellationCheckpoint | None = None,
    response_observer: Callable[[], None] | None = None,
    rate_limiter: DomainRateLimiter | None = None,
    domain_rate_limit: float = 0,
) -> FetchOutcome:
    async def attempt() -> FetchOutcome:
        try:
            return await _fetch_page(
                fetcher_cls,
                url,
                target,
                target.fetcher,
                adaptive,
                retryable_status,
                adaptive_dir,
                proxy_url,
                artifacts_dir,
                budget,
                cancellation_guard,
                response_observer,
                rate_limiter,
                domain_rate_limit,
            )
        except BaseException:
            if isinstance(fetcher_cls, (BasicSession, BrowserSession)):
                # RetryHandler owns retries. A failed attempt loses its session
                # state before backoff; the next attempt creates fresh resources.
                await await_cleanup(fetcher_cls.aclose())
            raise

    return await retry_handler.execute(attempt)


def _prepare_scrape_context(
    target: TargetConfig,
    retry: RetryConfig,
    adaptive_dir: str | None,
    budget: RunBudget | None,
    cancellation_guard: CancellationCheckpoint | None,
    response_observer: Callable[[], None] | None,
    rate_limiter: DomainRateLimiter | None,
    domain_rate_limit: float,
    shared_session: BrowserSession | None = None,
) -> ScrapeContext:
    resolved_adaptive_dir = adaptive_dir or get_settings().adaptive_dir
    fetcher = _FETCHER_CLASSES[target.fetcher]
    if shared_session is not None:
        fetcher = shared_session
    elif fetcher is Fetcher:
        fetcher = BasicSession()
    elif fetcher in (PlayWrightFetcher, StealthyFetcher):
        fetcher = BrowserSession(fetcher)
    return ScrapeContext(
        fetcher_cls=fetcher,
        retry_handler=RetryHandler(
            retry,
            budget=budget,
            cancellation_guard=cancellation_guard,
        ),
        retryable_status=set(retry.retryable_status),
        adaptive_dir=resolved_adaptive_dir,
        budget=budget,
        cancellation_guard=cancellation_guard,
        response_observer=response_observer,
        rate_limiter=rate_limiter,
        domain_rate_limit=domain_rate_limit,
    )


async def _scrape_first_page(
    *,
    context: ScrapeContext,
    target: TargetConfig,
    result: TargetResult,
    adaptive: bool,
    proxy_url: str | None,
    artifacts_dir: str | None,
) -> Any:
    outcome = await _fetch_target_page(
        context.retry_handler,
        context.fetcher_cls,
        target.url,
        target,
        adaptive,
        context.retryable_status,
        context.adaptive_dir,
        proxy_url,
        artifacts_dir,
        context.budget,
        context.cancellation_guard,
        context.response_observer,
        context.rate_limiter,
        context.domain_rate_limit,
    )
    await cancellation_checkpoint(
        context.cancellation_guard,
        "after_first_page_fetch",
    )
    result.debug = outcome.debug
    result.recorded_at = (outcome.debug.get("page_cache") or {}).get("recorded_at")
    need_selector_debug = not result.debug.pop("_selector_debug_computed", False)
    selector_debug, page_data = await run_thread_work(
        _extract_first_page,
        outcome.page,
        target,
        budget=context.budget,
        adaptive=adaptive,
        need_selector_debug=need_selector_debug,
        transform_cache=context.transform_cache,
        xpath_cache=context.xpath_cache,
        run_budget=context.budget,
    )
    if selector_debug is not None:
        result.debug.update(selector_debug)
    result.data.extend(page_data)
    result.pages_scraped = 1
    return outcome.page


def _finalize_target_success(result: TargetResult, target: TargetConfig) -> None:
    rendered_classification = classify_rendered_outcome(
        result.debug or {},
        result.data,
        has_item_selector=target.item_selector is not None,
    )
    if rendered_classification is not None and result.debug is not None:
        result.debug["classification"] = rendered_classification.value
    result.status = TargetStatus.success


def _handle_selector_execution_failure(
    result: TargetResult,
    target: TargetConfig,
    exc: SelectorExecutionError,
) -> None:
    detail = redact_userinfo_in_text(str(exc))
    result.status = TargetStatus.failed
    result.error_type = ErrorType.selector_engine_error
    result.error_detail = detail
    result.debug = result.debug or default_debug_blob(target.fetcher, target, target.url)
    result.debug["classification"] = ErrorType.selector_engine_error.value
    result.debug["selector_failure"] = exc.debug
    result.errors.append(detail)


def _handle_scrape_exception(
    result: TargetResult,
    target: TargetConfig,
    exc: Exception,
) -> None:
    error_type, http_status, debug = classify_fetch_exception(exc, target.fetcher)
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    detail = redact_userinfo_in_text(detail)
    result.status = TargetStatus.failed
    result.error_type = error_type
    result.http_status = http_status
    result.error_detail = detail
    result.debug = debug or result.debug or default_debug_blob(target.fetcher, target, target.url)
    result.debug.setdefault("classification", error_type.value)
    result.errors.append(detail)


async def scrape_target(
    target: TargetConfig,
    adaptive: bool,
    retry: RetryConfig,
    adaptive_dir: str | None = None,
    proxy_url: str | None = None,
    artifacts_dir: str | None = None,
    budget: RunBudget | None = None,
    cancellation_guard: CancellationCheckpoint | None = None,
    response_observer: Callable[[], None] | None = None,
    rate_limiter: DomainRateLimiter | None = None,
    domain_rate_limit: float = 0,
) -> TargetResult:
    """Fetch a URL, apply selectors, and handle pagination."""
    result = TargetResult(url=target.url)
    pool = current_browser_pool() if target.fetcher is not FetcherType.basic else None
    shared_session: BrowserSession | None = None
    context: ScrapeContext | None = None

    try:
        resolved_adaptive_dir = adaptive_dir or get_settings().adaptive_dir
        if adaptive:
            await asyncio.to_thread(
                Path(resolved_adaptive_dir).mkdir,
                parents=True,
                exist_ok=True,
            )
        shared_session = (
            await pool.acquire(target, proxy_url, _FETCHER_CLASSES[target.fetcher])
            if pool is not None
            else None
        )
        context = _prepare_scrape_context(
            target,
            retry,
            resolved_adaptive_dir,
            budget,
            cancellation_guard,
            response_observer,
            rate_limiter,
            domain_rate_limit,
            shared_session,
        )
        try:
            first_page = await _scrape_first_page(
                context=context,
                target=target,
                result=result,
                adaptive=adaptive,
                proxy_url=proxy_url,
                artifacts_dir=artifacts_dir,
            )
            await paginate_target(
                page=first_page,
                target=target,
                result=result,
                fetch_target_page=_fetch_target_page,
                extract_page_data=lambda page, target: _extract_page_data(
                    page,
                    target,
                    budget=context.budget,
                    transform_cache=context.transform_cache,
                    xpath_cache=context.xpath_cache,
                ),
                retry_handler=context.retry_handler,
                fetcher_cls=context.fetcher_cls,
                adaptive=adaptive,
                retryable_status=context.retryable_status,
                adaptive_dir=context.adaptive_dir,
                proxy_url=proxy_url,
                artifacts_dir=artifacts_dir,
                budget=context.budget,
                cancellation_guard=context.cancellation_guard,
                rate_limiter=context.rate_limiter,
                domain_rate_limit=context.domain_rate_limit,
            )
            if context.budget is not None:
                context.budget.check_deadline()
            _finalize_target_success(result, target)
        except (BudgetExceeded, RunOwnershipError):
            raise
        except SelectorExecutionError as exc:
            _handle_selector_execution_failure(result, target, exc)
        except Exception as exc:
            _handle_scrape_exception(result, target, exc)
    finally:
        if pool is not None and shared_session is not None:
            # The run's pool keeps the browser for the next target of this group.
            await await_cleanup(pool.release(shared_session))
        elif context is not None and isinstance(
            context.fetcher_cls, (BasicSession, BrowserSession)
        ):
            await await_cleanup(context.fetcher_cls.aclose())

    return result
