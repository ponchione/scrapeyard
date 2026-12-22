"""Pagination helpers for scraper target processing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any, cast
from urllib.parse import quote_plus, unquote_plus, urljoin, urlsplit, urlunsplit

from scrapeyard.common.budgets import RunBudget
from scrapeyard.common.run_threads import run_thread_work
from scrapeyard.config.schema import PaginationMode, TargetConfig
from scrapeyard.engine.page_cache import earliest_recorded_at, replay_active
from scrapeyard.engine.resilience import RetryableError
from scrapeyard.engine.scrape_models import (
    CLICK_PAGINATION_ATTRIBUTE,
    ClickPaginationResult,
    ClickSnapshot,
    FetchError,
    FetchOutcome,
    ScrapeStop,
    TargetResult,
)
from scrapeyard.engine.selectors import select_elements_strict
from scrapeyard.engine.url_guard import (
    UnsafeURLError,
    URLResolutionError,
    assert_public_url,
    canonical_url_key,
    public_dns_hostname,
)
from scrapeyard.engine.url_verdicts import assert_public_url_in_run
from scrapeyard.queue.cancellation import (
    CancellationCheckpoint,
    cancellation_checkpoint,
)

FetchPage = Callable[[str], Awaitable[FetchOutcome]]
ExtractPage = Callable[[object], list[dict[str, Any]]]


_HTML_ASCII_WHITESPACE = " \t\n\r\f"


def resolve_href(element: object, base_url: str) -> str | None:
    """Return an absolute URL for a next-page element or None."""
    href = element if isinstance(element, str) else cast(Any, element).attrib.get("href")
    if not href:
        return None
    href = str(href).strip(_HTML_ASCII_WHITESPACE)
    if not href:
        return None
    return urljoin(base_url, href)


async def _pagination_url_is_safe(
    url: str,
    *,
    budget: RunBudget | None,
    cancellation_guard: CancellationCheckpoint | None,
) -> bool:
    if replay_active():
        # Replay never fetches, so there is no destination to resolve. The
        # lexical checks still apply: the recording run stopped at a refused
        # URL, and such a URL has no pagination key.
        try:
            public_dns_hostname(url)
        except UnsafeURLError:
            return False
        return True
    await cancellation_checkpoint(
        cancellation_guard,
        "before_pagination_dns_validation",
    )
    if budget is not None:
        budget.check_deadline()
    try:
        await assert_public_url_in_run(
            assert_public_url,
            url,
            run_budget=budget,
            allow_unresolved=False,
        )
    except UnsafeURLError:
        return False
    except URLResolutionError:
        # The actual fetch repeats DNS validation inside RetryHandler. Continue
        # to that path so resolver availability failures consume retry policy,
        # while concrete unsafe destinations remain permanently blocked above.
        return True
    await cancellation_checkpoint(
        cancellation_guard,
        "after_pagination_dns_validation",
    )
    if budget is not None:
        budget.check_deadline()
    return True


def with_query_param(url: str, name: str, value: int) -> str:
    """Return ``url`` with query parameter ``name`` set to ``value``.

    Other query segments are preserved byte for byte, in order. The first
    existing occurrence of ``name`` is replaced and later duplicates dropped.
    """
    parts = urlsplit(url)
    segments = [segment for segment in parts.query.split("&") if segment] if parts.query else []
    replacement = f"{quote_plus(name, safe='[]')}={value}"
    rebuilt: list[str] = []
    replaced = False
    for segment in segments:
        key = unquote_plus(segment.split("=", 1)[0])
        if key == name:
            if not replaced:
                rebuilt.append(replacement)
                replaced = True
            continue
        rebuilt.append(segment)
    if not replaced:
        rebuilt.append(replacement)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(rebuilt), ""))


def page_data_fingerprint(page_data: list[dict[str, Any]]) -> str:
    """Stable identity of one page's extracted records, for repeat detection."""
    encoded = json.dumps(page_data, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def paginate_target(
    *,
    page: object,
    target: TargetConfig,
    result: TargetResult,
    fetch_page: FetchPage,
    extract_page: ExtractPage,
    budget: RunBudget | None = None,
    cancellation_guard: CancellationCheckpoint | None = None,
) -> None:
    """Follow *target*'s pagination from *page*, adding each page's records to *result*."""
    pagination = target.pagination
    if pagination is None:
        result.pagination_stop_reason = "not_configured"
        return

    if pagination.mode is PaginationMode.click:
        await _extract_click_pages(
            page=page,
            result=result,
            extract_page=extract_page,
            budget=budget,
            cancellation_guard=cancellation_guard,
        )
        return

    page_param = pagination.page_param
    base_url = (result.debug.get("final_url") if result.debug else None) or target.url
    current_url = base_url
    seen_urls = {canonical_url_key(target.url), canonical_url_key(base_url)}
    seen_pages: set[str] | None = None
    # Inspect the last permitted page too: execution success alone does not
    # establish that pagination exhausted the configured listing scope.
    for page_number in range(1, pagination.max_pages + 1):
        await cancellation_checkpoint(
            cancellation_guard,
            "before_pagination_page",
        )
        if budget is not None:
            budget.check_deadline()
        next_url: str | None = None
        next_key: str | None = None
        if pagination.next is not None:
            # In page_param mode, a configured next element only signals that
            # another page exists.
            next_links = await run_thread_work(
                select_elements_strict,
                page,
                pagination.next,
                run_budget=budget,
                operation="select_pagination_next",
                adaptive_save=False,
                adaptive_relocate=False,
            )
            if not next_links:
                result.pagination_stop_reason = "exhausted"
                break
            if page_param is None:
                next_url = resolve_href(next_links[0], current_url)
                if not next_url:
                    result.pagination_stop_reason = "invalid_next_link"
                    break
                try:
                    public_dns_hostname(next_url)
                except UnsafeURLError:
                    result.pagination_stop_reason = "unsafe_next_url"
                    break
                next_key = canonical_url_key(next_url)
                if next_key in seen_urls:
                    result.pagination_stop_reason = "repeated_url"
                    break
        if page_number == pagination.max_pages:
            result.pagination_stop_reason = "max_pages"
            break
        if page_param is not None:
            # Every page derives from the first page's final URL, so a redirect
            # on a later page cannot change the numbering base.
            next_url = with_query_param(
                base_url,
                page_param,
                pagination.page_first + page_number * pagination.page_step,
            )
        assert next_url is not None  # Enforced by PaginationConfig validation.
        if not await _pagination_url_is_safe(
            next_url,
            budget=budget,
            cancellation_guard=cancellation_guard,
        ):
            result.pagination_stop_reason = "unsafe_next_url"
            break
        if next_key is None:
            next_key = canonical_url_key(next_url)
            if next_key in seen_urls:
                result.pagination_stop_reason = "repeated_url"
                break

        try:
            next_outcome = await fetch_page(next_url)
        except ScrapeStop as stop:
            # Keep pages already extracted; report why Scrapeyard stopped paginating.
            result.pagination_stop_reason = cast(Any, stop.pagination_stop_reason)
            result.errors.append(str(stop))
            break
        except (FetchError, RetryableError) as exc:
            if exc.status != 404:
                raise
            # Usually the listing ended, but a page missing from its middle
            # answers the same, so this never counts as exhausted.
            result.pagination_stop_reason = "page_not_found"
            result.errors.append(f"Page {page_number + 1} was not found (HTTP 404)")
            break
        await cancellation_checkpoint(
            cancellation_guard,
            "after_pagination_fetch",
        )
        recorded_at = (next_outcome.debug.get("page_cache") or {}).get("recorded_at")
        result.recorded_at = earliest_recorded_at(result.recorded_at, recorded_at)
        final_url = next_outcome.debug.get("final_url") or next_url
        final_key = canonical_url_key(final_url)
        if final_key in seen_urls:
            result.pagination_stop_reason = "repeated_url"
            break
        seen_urls.add(next_key)
        seen_urls.add(final_key)
        page = next_outcome.page
        if page_param is None:
            current_url = final_url
        page_data = await run_thread_work(
            extract_page,
            page,
            run_budget=budget,
        )
        if page_param is not None:
            if not page_data:
                result.pages_scraped += 1
                result.pagination_stop_reason = "exhausted"
                break
            if seen_pages is None:
                seen_pages = {
                    await run_thread_work(page_data_fingerprint, result.data, run_budget=budget)
                }
            fingerprint = await run_thread_work(
                page_data_fingerprint,
                page_data,
                run_budget=budget,
            )
            if fingerprint in seen_pages:
                # Past the end, some listings serve an earlier page again.
                result.pagination_stop_reason = "repeated_page"
                break
            seen_pages.add(fingerprint)
        result.data.extend(page_data)
        result.pages_scraped += 1
        await cancellation_checkpoint(
            cancellation_guard,
            "after_pagination_page",
        )


def _extract_click_snapshot(
    snapshot: ClickSnapshot,
    extract_page: ExtractPage,
) -> list[dict[str, Any]]:
    # The parse tree exists only while this page is extracted.
    with snapshot.parsed() as page:
        return extract_page(page)


async def _extract_click_pages(
    *,
    page: object,
    result: TargetResult,
    extract_page: ExtractPage,
    budget: RunBudget | None,
    cancellation_guard: CancellationCheckpoint | None,
) -> None:
    click_result = getattr(page, CLICK_PAGINATION_ATTRIBUTE, None)
    if not isinstance(click_result, ClickPaginationResult):
        result.pagination_stop_reason = "unknown"
        return
    for snapshot in click_result.pages:
        await cancellation_checkpoint(
            cancellation_guard,
            "before_pagination_page",
        )
        if budget is not None:
            budget.check_deadline()
        page_data = await run_thread_work(
            _extract_click_snapshot,
            snapshot,
            extract_page,
            run_budget=budget,
        )
        result.data.extend(page_data)
        result.pages_scraped += 1
        await cancellation_checkpoint(
            cancellation_guard,
            "after_pagination_page",
        )
    result.pagination_stop_reason = cast(Any, click_result.stop_reason)
    if click_result.stop_detail:
        result.errors.append(click_result.stop_detail)
