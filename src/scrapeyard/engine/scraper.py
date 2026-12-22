"""Scrapling-based scraping engine — fetches URLs, applies selectors, handles pagination."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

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
    """What every page fetch and extraction of one target shares."""

    target: TargetConfig
    session: BasicSession | BrowserSession
    retry_handler: RetryHandler
    retryable_status: set[int]
    # Scrapling parser options for adaptive matching; empty when it is off.
    adaptive_config: dict[str, Any]
    proxy_url: str | None
    artifacts_dir: str | None
    budget: RunBudget | None
    cancellation_guard: CancellationCheckpoint | None
    # Called, possibly more than once, when the site has answered.
    response_observer: Callable[[], None]
    rate_limiter: DomainRateLimiter | None
    domain_rate_limit: float
    transform_cache: TransformCache = field(default_factory=dict)
    xpath_cache: XPathCache = field(default_factory=dict)

    async def acquire_rate_limit(self, url: str) -> None:
        """Throttle one top-level network attempt at its actual request boundary."""
        if self.rate_limiter is None:
            return
        await cancellation_checkpoint(self.cancellation_guard, "before_rate_limit_wait")
        acquire = self.rate_limiter.acquire(url_host_label(url), self.domain_rate_limit)
        if self.budget is None:
            await acquire
        else:
            await self.budget.wait_for(acquire)
        await cancellation_checkpoint(self.cancellation_guard, "after_rate_limit_wait")


class _RecordBytes:
    """Reserve one record's result bytes, and count what it has reserved."""

    __slots__ = ("_budget", "reserved")

    def __init__(self, budget: RunBudget) -> None:
        self._budget = budget
        self.reserved = 0

    def __call__(self, amount: int) -> None:
        self._budget.reserve_estimated_result_bytes(amount)
        self.reserved += amount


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

    # Relocating a field takes a page-wide search. With an item selector, a field
    # some items lack is normal: search only for fields that no item has.
    relocate_missing = target.item_selector is not None and is_adaptive_scope(page)
    extracted: list[tuple[Any, dict[str, Any], _RecordBytes | None]] = []
    for element in items:
        record_bytes = None if budget is None else _RecordBytes(budget)
        item_data = extract_selectors_strict(
            element,
            target.selectors,
            reserve_output_bytes=record_bytes,
            transform_cache=resolved_transform_cache,
            xpath_cache=resolved_xpath_cache,
            adaptive_relocate=not relocate_missing,
        )
        extracted.append((element, item_data, record_bytes))

    if relocate_missing:
        for name, selector in target.selectors.items():
            if any(item_data[name] is not None for _, item_data, _ in extracted):
                continue
            for element, item_data, record_bytes in extracted:
                item_data[name] = extract_selector_value_strict(
                    element,
                    selector,
                    field_name=name,
                    reserve_output_bytes=record_bytes,
                    transform_cache=resolved_transform_cache,
                    xpath_cache=resolved_xpath_cache,
                    adaptive_save=False,
                )

    for element, item_data, record_bytes in extracted:
        enrich_item_detection(
            item_data,
            element,
            target.map_detection,
            target.stock_detection,
            budget=budget,
            xpath_cache=resolved_xpath_cache,
        )
        if budget is not None and record_bytes is not None:
            # Selector extraction already reserved the base dictionary, so only
            # reserve what enrichment added, and the record's array separator.
            budget.reserve_estimated_result_bytes(
                max(0, compact_json_size(item_data) - record_bytes.reserved) + 1
            )
    return [item_data for _, item_data, _ in extracted]


def _adaptive_config(target: TargetConfig, adaptive_dir: str) -> dict[str, Any]:
    """Return Scrapling parser options for adaptive matching."""
    scheme = urlsplit(target.url).scheme or "https"
    adaptive_domain = (
        target.adaptive_domain.strip().lower()
        if target.adaptive_domain
        else url_host_label(target.url)
    )
    return {
        "auto_match": True,
        "storage_args": {
            "storage_file": str(Path(adaptive_dir) / "scrapling.db"),
            "url": f"{scheme}://{adaptive_domain}/",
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
    context: ScrapeContext,
    session: BasicSession,
    url: str,
    call_kwargs: dict[str, Any],
    debug: dict[str, Any],
) -> Any:
    """Follow basic-fetch redirects only after validating each destination."""
    budget = context.budget
    site = url_site(context.target.url)
    current_url = url
    redirects: list[str] = []
    for _ in range(_MAX_BASIC_REDIRECTS + 1):
        request_url = current_url
        request_kwargs = dict(call_kwargs)
        if context.proxy_url is None:
            resolved = await resolve_public_url_in_run(
                resolve_public_url,
                current_url,
                run_budget=budget,
            )
            request_url = resolved.connect_url
            request_kwargs["headers"] = {"Host": resolved.host_header}
            request_kwargs["extensions"] = {"sni_hostname": resolved.sni_hostname}
        else:
            await _assert_fetch_url(current_url, require_resolved_dns=True, budget=budget)
        await context.acquire_rate_limit(current_url)
        if budget is not None:
            await budget.reserve_requests()
            budget.traffic.request(current_url, site, "document")
        response = await fetch_basic_response(
            session,
            request_url,
            request_kwargs,
            logical_url=current_url,
            budget=budget,
        )
        drop_self_reference(response)
        context.response_observer()
        if request_url != current_url:
            # Parsing, redirect joining, and public diagnostics use the logical
            # URL, never the implementation-only pinned IP URL.
            response.url = current_url
        await cancellation_checkpoint(context.cancellation_guard, "after_fetch")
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


def _requires_verified_dns(target: TargetConfig, proxy_url: str | None) -> bool:
    if proxy_url is not None:
        return True
    return bool(
        target.fetcher is FetcherType.dynamic
        and target.browser is not None
        and target.browser.cdp_url is not None
    )


def _selector_debug(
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


def _extract_first_page(
    context: ScrapeContext,
    page: Any,
    *,
    need_selector_debug: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    target = context.target
    selector_debug: dict[str, Any] | None = None
    items: list[Any] | None = None
    if need_selector_debug:
        if target.item_selector is not None:
            items = select_items_strict(
                page,
                target.item_selector,
                xpath_cache=context.xpath_cache,
                adaptive_relocate=False,
            )
        selector_debug = _selector_debug(page, target, items, xpath_cache=context.xpath_cache)
        if not items and is_adaptive_scope(page):
            # The counts show what the selectors match as written; extraction relocates.
            items = None
    page_data = _extract_page_data(
        page,
        target,
        budget=context.budget,
        transform_cache=context.transform_cache,
        xpath_cache=context.xpath_cache,
        items=items,
    )
    if context.adaptive_config:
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
    context: ScrapeContext,
    cache: PageCache,
    url: str,
) -> FetchOutcome:
    """Serve a recorded page (and click snapshots) without any network access."""
    target = context.target
    fetcher = target.fetcher.value
    budget = context.budget
    cached = await run_thread_work(cache.load, url, fetcher, run_budget=budget)
    if cached is None:
        raise PageCacheMiss(url)
    parser_arguments = {
        **_FETCHER_CLASSES[target.fetcher]._generate_parser_arguments(),
        **context.adaptive_config,
    }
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
                fetcher,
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
    debug = default_debug_blob(target.fetcher, target, url)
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


async def _fetch_page(context: ScrapeContext, url: str) -> FetchOutcome:
    """Fetch a single page using the appropriate Scrapling method."""
    target = context.target
    fetcher_type = target.fetcher
    proxy_url = context.proxy_url
    budget = context.budget
    page_cache = current_page_cache(url)
    if page_cache is not None and page_cache.mode is PageCacheMode.replay:
        return await _replay_cached_page(context, page_cache, url)
    # Counts every top-level attempt (retries and pagination included) before
    # any request, and refuses hosts over budget or cooling down after a denial.
    await admit_page(url)

    call_kwargs: dict[str, Any] = {"custom_config": context.adaptive_config}
    debug = default_debug_blob(fetcher_type, target, url)
    require_resolved_dns = _requires_verified_dns(target, proxy_url)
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

    if isinstance(context.session, BasicSession):
        fetch_timeout = get_settings().basic_fetch_timeout_seconds
        if budget is not None:
            budget.check_deadline()
            fetch_timeout = min(fetch_timeout, max(budget.remaining_seconds, 0.001))
        call_kwargs["timeout"] = fetch_timeout
        if proxy_url is not None:
            call_kwargs["proxy"] = proxy_url
        response = await _fetch_basic_with_safe_redirects(
            context,
            context.session,
            url,
            call_kwargs,
            debug,
        )
    else:
        await _assert_fetch_url(
            url,
            require_resolved_dns=require_resolved_dns,
            budget=budget,
        )
        call_kwargs.update(browser_fetch_kwargs(target, fetcher_type, proxy_url=proxy_url))
        await context.acquire_rate_limit(url)
        response, capture = await fetch_browser_response(
            context.session,
            url,
            target,
            fetcher_type,
            call_kwargs,
            context.artifacts_dir,
            require_resolved_dns=require_resolved_dns,
            budget=budget,
            response_observer=context.response_observer,
        )
        context.response_observer()
        await cancellation_checkpoint(context.cancellation_guard, "after_fetch")
        debug.update(capture)

    drop_self_reference(response)
    materialized_html = await _populate_fetch_debug(debug, response, url, budget=budget)
    await _assert_fetch_url(
        debug["final_url"],
        require_resolved_dns=require_resolved_dns,
        budget=budget,
    )
    if response.status and response.status >= 400:
        if response.status in context.retryable_status:
            raise RetryableError(response.status, debug=debug)
        raise FetchError(response.status, debug=debug)
    # Check every fetched page before pagination or empty-result retries. A
    # normal catalogue can contain account/consent text alongside valid cards.
    if classify_page_signals(debug) in ACCESS_DENIAL_TYPES:
        counts = await run_thread_work(_selector_debug, response, target, run_budget=budget)
        debug.update(counts)
        if not page_shows_expected_content(counts):
            raise FetchError(response.status, debug=debug)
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


async def _fetch_target_page(context: ScrapeContext, url: str) -> FetchOutcome:
    """Fetch one page under the target's retry policy."""

    async def attempt() -> FetchOutcome:
        try:
            return await _fetch_page(context, url)
        except BaseException:
            # RetryHandler owns retries. A failed attempt loses its session
            # state before backoff; the next attempt creates fresh resources.
            await await_cleanup(context.session.aclose())
            raise

    return await context.retry_handler.execute(attempt)


async def _scrape_first_page(context: ScrapeContext, result: TargetResult) -> Any:
    outcome = await _fetch_target_page(context, context.target.url)
    await cancellation_checkpoint(context.cancellation_guard, "after_first_page_fetch")
    result.debug = outcome.debug
    result.recorded_at = (outcome.debug.get("page_cache") or {}).get("recorded_at")
    selector_debug, page_data = await run_thread_work(
        _extract_first_page,
        context,
        outcome.page,
        need_selector_debug=not result.debug.pop("_selector_debug_computed", False),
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
    fetcher_cls = _FETCHER_CLASSES[target.fetcher]
    pool = current_browser_pool() if target.fetcher is not FetcherType.basic else None
    session: BasicSession | BrowserSession | None = None

    try:
        adaptive_config: dict[str, Any] = {}
        if adaptive:
            resolved_adaptive_dir = adaptive_dir or get_settings().adaptive_dir
            await asyncio.to_thread(
                Path(resolved_adaptive_dir).mkdir,
                parents=True,
                exist_ok=True,
            )
            adaptive_config = _adaptive_config(target, resolved_adaptive_dir)
        if pool is not None:
            session = await pool.acquire(target, proxy_url, fetcher_cls)
        elif target.fetcher is FetcherType.basic:
            session = BasicSession()
        else:
            session = BrowserSession(fetcher_cls)
        context = ScrapeContext(
            target=target,
            session=session,
            retry_handler=RetryHandler(
                retry,
                budget=budget,
                cancellation_guard=cancellation_guard,
            ),
            retryable_status=set(retry.retryable_status),
            adaptive_config=adaptive_config,
            proxy_url=proxy_url,
            artifacts_dir=artifacts_dir,
            budget=budget,
            cancellation_guard=cancellation_guard,
            response_observer=response_observer or (lambda: None),
            rate_limiter=rate_limiter,
            domain_rate_limit=domain_rate_limit,
        )
        try:
            first_page = await _scrape_first_page(context, result)
            await paginate_target(
                page=first_page,
                target=target,
                result=result,
                fetch_page=lambda url: _fetch_target_page(context, url),
                extract_page=lambda page: _extract_page_data(
                    page,
                    target,
                    budget=budget,
                    transform_cache=context.transform_cache,
                    xpath_cache=context.xpath_cache,
                ),
                budget=budget,
                cancellation_guard=cancellation_guard,
            )
            if budget is not None:
                budget.check_deadline()
            _finalize_target_success(result, target)
        except (BudgetExceeded, RunOwnershipError):
            raise
        except SelectorExecutionError as exc:
            _handle_selector_execution_failure(result, target, exc)
        except Exception as exc:
            _handle_scrape_exception(result, target, exc)
    finally:
        if pool is not None and isinstance(session, BrowserSession):
            # The run's pool keeps the browser for the next target of this group.
            await await_cleanup(pool.release(session))
        elif session is not None:
            await await_cleanup(session.aclose())

    return result
