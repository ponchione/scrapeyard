"""Exception and rendered-output classification helpers for scraping."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import httpx

from scrapeyard.config.schema import FetcherType
from scrapeyard.config.transforms import TransformOutputLimitError, TransformTimeoutError
from scrapeyard.engine.resilience import (
    RetryableError,
    has_extracted_value,
    is_invalid_location_protocol_error,
)
from scrapeyard.engine.scrape_models import FetchError, ScrapeStop
from scrapeyard.engine.url_guard import UnsafeURLError, URLResolutionError
from scrapeyard.models.job import ErrorType

ACCESS_DENIAL_TYPES = frozenset({
    ErrorType.blocked_response,
    ErrorType.challenge_page,
    ErrorType.consent_gate,
    ErrorType.login_gate,
})

_CHALLENGE_MARKERS = (
    "captcha",
    "cf-challenge",
    "challenge page",
    "verify you are human",
    "press and hold",
    "security check",
    "bot verification",
    "akam-sw.js",
    "service worker bootstrap",
    "sec-if-cpt-container",
    "akamai",
)
_CONSENT_MARKERS = (
    "consent",
    "privacy settings",
    "accept cookies",
    "your privacy choices",
)
_LOGIN_MARKERS = (
    "sign in",
    "log in",
    "my account",
    "login required",
)
_BLOCK_MARKERS = (
    "access denied",
    "access blocked",
    "temporarily blocked",
    "request blocked",
    "forbidden",
)
_PROXY_MARKERS = (
    "proxy",
    "tunnel",
    "authentication required",
    "econnrefused",
    "connection refused",
)
_BROWSER_ERROR_MARKERS = (
    "playwright",
    "browser",
    "page.goto",
    "target page",
    "executable",
    "chromium",
    "webkit",
    "firefox",
)
_NETWORK_ERROR_MARKERS = (
    "connection",
    "dns",
    "tls",
    "ssl",
    "certificate",
    "network",
    "socket",
)


# Browser errors quote the URL they were loading, which the markers must not
# match: a product ID containing 407 is no proxy refusal.
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+")


# What a page shows is its markup without scripts, styles, comments and tags. An
# excerpt can end inside any of them.
_UNSEEN_MARKUP = re.compile(
    r"<(script|style)\b.*?(?:</\1\s*>|$)|<!--.*?(?:-->|$)|<[^>]*(?:>|$)",
    re.IGNORECASE | re.DOTALL,
)


def _token_match(text: str, tokens: tuple[str, ...]) -> bool:
    return any(token in text for token in tokens)


def _debug_signal_blob(debug: dict[str, Any]) -> str:
    parts: list[str] = [
        str(debug.get("page_title") or ""),
        str(debug.get("html_excerpt") or ""),
    ]
    for message in debug.get("console_messages") or []:
        if isinstance(message, dict):
            parts.append(str(message.get("type") or ""))
            parts.append(str(message.get("text") or ""))
        else:
            parts.append(str(message))
    for failure in debug.get("request_failures") or []:
        if isinstance(failure, dict):
            parts.append(str(failure.get("url") or ""))
            parts.append(str(failure.get("method") or ""))
            parts.append(str(failure.get("resource_type") or ""))
            parts.append(str(failure.get("error_text") or ""))
        else:
            parts.append(str(failure))
    return "\n".join(part.lower() for part in parts if part)


def _shown_text(debug: dict[str, Any]) -> str:
    excerpt = _UNSEEN_MARKUP.sub(" ", str(debug.get("html_excerpt") or ""))
    return f"{debug.get('page_title') or ''}\n{excerpt}".lower()


def classify_page_signals(debug: dict[str, Any]) -> ErrorType | None:
    blob = _debug_signal_blob(debug)
    if not blob:
        return None
    if _token_match(blob, _CHALLENGE_MARKERS):
        return ErrorType.challenge_page
    # Ordinary shops load consent scripts, so these two count only where a
    # visitor would read them.
    shown = _shown_text(debug)
    if _token_match(shown, _CONSENT_MARKERS):
        return ErrorType.consent_gate
    if _token_match(shown, _LOGIN_MARKERS):
        return ErrorType.login_gate
    if _token_match(blob, _BLOCK_MARKERS):
        return ErrorType.blocked_response
    return None


def page_shows_expected_content(debug: Mapping[str, Any]) -> bool:
    """Whether a page's selector counts show the content its target expects.

    Access markers also appear on ordinary pages: every MidwayUSA page embeds
    Akamai's bot-manager script ("akamai", "sec-if-cpt-container"), and listings
    link to "my account" or show cookie banners. A page signal is an access
    denial only on a page without that content: no item matched the item
    selector, or no field selector matched.
    """
    if debug.get("item_selector_count") == 0:
        return False
    selector_counts = debug.get("selector_counts") or {}
    return any(count > 0 for count in selector_counts.values())


def classify_rendered_outcome(
    debug: dict[str, Any],
    data: list[dict[str, Any]],
    *,
    has_item_selector: bool,
) -> ErrorType | None:
    selector_counts = debug.get("selector_counts") or {}
    item_selector_count = debug.get("item_selector_count")
    has_selector_match = any(count > 0 for count in selector_counts.values())
    shows_expected_content = item_selector_count != 0 and has_selector_match
    # Same rule as the fetch-time check: a rendered page that later fails
    # result validation is a validation failure, not a host-wide denial.
    if not shows_expected_content:
        signal_classification = classify_page_signals(debug)
        if signal_classification is not None:
            return signal_classification

    if has_item_selector:
        if item_selector_count is None:
            return None
        if item_selector_count == 0:
            return ErrorType.rendered_empty
        return None if has_selector_match else ErrorType.selector_miss

    if selector_counts and not has_selector_match:
        return ErrorType.rendered_empty
    if any(has_extracted_value(value) for row in data for value in row.values()):
        return None
    if has_selector_match:
        return ErrorType.selector_miss
    return ErrorType.rendered_empty


def classify_fetch_exception(
    exc: Exception,
    fetcher_type: FetcherType,
) -> tuple[ErrorType, int | None, dict[str, Any] | None]:
    """Map low-level fetch exceptions to structured Scrapeyard error types."""
    debug = getattr(exc, "debug", None)
    if isinstance(exc, ScrapeStop):
        # Scrapeyard stopped itself; no request reached the site.
        return exc.error_type, None, debug
    if isinstance(exc, RetryableError | FetchError):
        if isinstance(exc, FetchError) and debug and (not exc.status or exc.status < 400):
            # Below 400 the fetch raised for the page's own access signal,
            # whatever success status it came with.
            signal = classify_page_signals(debug)
            if signal in ACCESS_DENIAL_TYPES:
                return signal, exc.status, debug
        if exc.status == 404:
            return ErrorType.http_not_found, exc.status, debug
        if exc.status in {401, 403, 429}:
            if debug:
                signal = classify_page_signals(debug)
                if isinstance(exc, FetchError):
                    return signal or ErrorType.blocked_response, exc.status, debug
                # Retryable denials have always reported blocked_response, and
                # clients match on it; only a detected challenge refines it.
                if signal is ErrorType.challenge_page:
                    return ErrorType.challenge_page, exc.status, debug
            return ErrorType.blocked_response, exc.status, debug
        return ErrorType.http_error, exc.status, debug
    if isinstance(exc, TransformTimeoutError | TransformOutputLimitError):
        # The page was fetched; a selector's value or its transform went past
        # a limit the deployment sets.
        return ErrorType.selector_engine_error, None, debug
    # BrowserTransportTimeout is a TimeoutError.
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return (
            ErrorType.navigation_timeout if fetcher_type != FetcherType.basic else ErrorType.timeout,
            None,
            debug,
        )
    if isinstance(exc, UnsafeURLError):
        return ErrorType.http_error, None, debug
    if isinstance(exc, URLResolutionError):
        return ErrorType.network_error, None, debug
    if isinstance(exc, httpx.ProxyError):
        return ErrorType.proxy_rejected, None, debug
    if is_invalid_location_protocol_error(exc):
        return ErrorType.http_error, None, debug
    if isinstance(exc, httpx.TransportError):
        return ErrorType.network_error, None, debug

    detail = _URL.sub("", f"{type(exc).__name__}: {exc}".lower())
    if _token_match(detail, _PROXY_MARKERS):
        return ErrorType.proxy_rejected, None, debug
    if fetcher_type != FetcherType.basic and _token_match(detail, _BROWSER_ERROR_MARKERS):
        return ErrorType.browser_error, None, debug
    if isinstance(exc, ConnectionError | OSError) or _token_match(detail, _NETWORK_ERROR_MARKERS):
        return ErrorType.network_error, None, debug
    return ErrorType.http_error, None, debug
