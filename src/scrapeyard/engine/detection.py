"""MAP detection and stock status classification for scraped listings."""

from __future__ import annotations

import hashlib
import logging
import math
import re
from functools import lru_cache
from typing import Any, cast

from scrapeyard.common.budgets import RunBudget
from scrapeyard.config.schema import (
    MapDetectionConfig,
    PricingVisibility,
    SelectorType,
    StockDetectionConfig,
    StockPatternConfig,
    StockStatus,
)
from scrapeyard.engine.dom_text import element_text_content
from scrapeyard.engine.selectors import XPathCache, select_fast_lxml

logger = logging.getLogger(__name__)

_CALL_PATTERN_RE = re.compile(r"\bcall\b", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

_CURRENCY_PREFIX = (
    r"(?:"
    r"(?:USD|CAD|AUD|EUR|GBP|JPY)(?:\s*[$€£¥]\s*|\s+)"
    r"|(?:US|CA|AU)\s*\$\s*"
    r"|[$€£¥]\s*"
    r")?"
)
_CURRENCY_SUFFIX = r"(?:\s+(?:USD|CAD|AUD|EUR|GBP|JPY))?"
_PRICE_AMOUNT = rf"{_CURRENCY_PREFIX}(?:\d{{1,3}}(?:,\d{{3}})*|\d+)(?:\.\d+)?{_CURRENCY_SUFFIX}"
_PRICE_RE = re.compile(
    rf"^\s*(?:from\s+)?{_PRICE_AMOUNT}"
    rf"(?:(?:\s*[-\u2013\u2014\u2212]\s*|\s+to\s+){_PRICE_AMOUNT})?"
    r"(?:\s*ea)?\s*$",
    re.IGNORECASE,
)


def enrich_item_detection(
    item_data: dict[str, Any],
    element: object,
    map_config: MapDetectionConfig | None,
    stock_config: StockDetectionConfig | None,
    *,
    budget: RunBudget | None = None,
    xpath_cache: XPathCache | None = None,
) -> None:
    """Add pricing_visibility, display_price_text, and stock_status to *item_data* in-place."""
    price_text = _price_text_if_non_numeric(item_data.get("price"))
    item_text: str | None = None
    if price_text is None:
        vis, display_text = PricingVisibility.explicit, None
    elif map_config is None:
        vis, display_text = PricingVisibility.unknown, None
    else:
        if map_config.text_patterns:
            _check_budget(budget)
            item_text = _get_element_text(element)
        vis, display_text = _detect_pricing_visibility(
            price_text,
            element,
            map_config,
            item_text=item_text or "",
            budget=budget,
            xpath_cache=xpath_cache,
        )
    item_data["pricing_visibility"] = vis
    item_data["display_price_text"] = display_text
    if not _has_usable_stock_signal(item_data.get("stock_signal")):
        raw_stock = item_data.get("stock_status")
        if _has_usable_stock_signal(raw_stock):
            item_data["stock_signal"] = raw_stock
    item_data["stock_status"] = detect_stock_status(
        item_data,
        element,
        stock_config,
        budget=budget,
        item_text=item_text,
        xpath_cache=xpath_cache,
    )


def _detect_pricing_visibility(
    price_text: str,
    element: object,
    config: MapDetectionConfig,
    *,
    item_text: str,
    budget: RunBudget | None,
    xpath_cache: XPathCache | None,
) -> tuple[PricingVisibility, str | None]:
    """Classify a listing whose price is not a number.

    The display text is set only when the visibility is ``map``.
    """
    text_visibility, display_text = _match_map_text_patterns(
        item_text,
        config.text_patterns,
        budget=budget,
    )
    if text_visibility is not None:
        return (text_visibility, display_text)

    for selector in config.css_selectors:
        _check_budget(budget)
        hits = _css_select(element, selector, xpath_cache=xpath_cache)
        if hits:
            display_text = next(filter(None, map(_get_element_text, hits)), None)
            return (
                (PricingVisibility.map, display_text)
                if display_text
                else (PricingVisibility.cart_only, None)
            )

    for pattern in config.price_value_patterns:
        _check_budget(budget)
        if _WHITESPACE_RE.sub(" ", pattern).strip() == price_text:
            return (PricingVisibility.cart_only, None)

    return (PricingVisibility.missing, None)


# ---------------------------------------------------------------------------
# Stock status detection
# ---------------------------------------------------------------------------


def detect_stock_status(
    item_data: dict[str, Any],
    element: object,
    config: StockDetectionConfig | None,
    *,
    budget: RunBudget | None = None,
    item_text: str | None = None,
    xpath_cache: XPathCache | None = None,
) -> StockStatus:
    """Classify a listing's stock status.

    The extracted ``stock_signal`` is checked before the element's own text and
    CSS selectors. *item_text* is that text when the caller already has it.
    """
    if config is None:
        return StockStatus.unknown

    normalized_item_text = None if item_text is None else item_text.lower()

    # Priority order for stock status detection — most restrictive first.
    entries: tuple[tuple[StockStatus, StockPatternConfig | None], ...] = (
        (StockStatus.out_of_stock, config.out_of_stock),
        (StockStatus.backorder, config.backorder),
        (StockStatus.preorder, config.preorder),
        (StockStatus.limited_stock, config.limited_stock),
        (StockStatus.in_stock, config.in_stock),
    )

    extracted_signal_text = _normalize_matchable_text(item_data.get("stock_signal"))
    if extracted_signal_text:
        extracted_signal_normalized = extracted_signal_text.lower()
        for status, extracted_patterns in entries:
            _check_budget(budget)
            if extracted_patterns is None or not extracted_patterns.text_patterns:
                continue
            if _stock_text_patterns_match(
                extracted_signal_normalized,
                extracted_patterns,
                budget=budget,
            ):
                return status

    for status, patterns in entries:
        _check_budget(budget)
        if patterns is None:
            continue
        if patterns.text_patterns:
            if normalized_item_text is None:
                _check_budget(budget)
                normalized_item_text = _get_element_text(element).lower()
            if _stock_text_patterns_match(
                normalized_item_text,
                patterns,
                budget=budget,
            ):
                return status
        for selector in patterns.css_selectors:
            _check_budget(budget)
            if _css_select(element, selector, xpath_cache=xpath_cache):
                return status

    return StockStatus.unknown


@lru_cache(maxsize=512)
def _normalize_text_pattern(pattern: str) -> str:
    return _WHITESPACE_RE.sub(" ", pattern).strip().lower()


def _stock_text_patterns_match(
    normalized_item_text: str,
    patterns: StockPatternConfig,
    *,
    budget: RunBudget | None,
) -> bool:
    """Return True if any text pattern in *patterns* matches *item_text*."""
    for pattern in patterns.text_patterns:
        _check_budget(budget)
        if _normalize_text_pattern(pattern) in normalized_item_text:
            return True
    return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _price_text_if_non_numeric(value: Any) -> str | None:
    """Return normalized price text when *value* is not a numeric price or range, else None."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int | float):
        return None if math.isfinite(value) else ""
    normalized = _normalize_matchable_text(value)
    if not normalized:
        return ""
    if _PRICE_RE.fullmatch(normalized) is not None:
        return None
    return normalized


def _slice_original_for_lower_span(text: str, lower_start: int, lower_end: int) -> str:
    if lower_start >= lower_end:
        return ""
    pos = 0
    orig_start = len(text)
    for index, ch in enumerate(text):
        step = len(ch.lower())
        if orig_start == len(text) and pos + step > lower_start:
            orig_start = index
        pos += step
        if pos >= lower_end:
            return text[orig_start : index + 1]
    return text[orig_start:]


def _match_map_text_patterns(
    item_text: str,
    patterns: list[str],
    *,
    budget: RunBudget | None,
) -> tuple[PricingVisibility | None, str | None]:
    normalized_item_text = item_text.lower()
    same_length = len(normalized_item_text) == len(item_text)
    first_map_match: tuple[PricingVisibility, str | None] | None = None
    for pattern in patterns:
        _check_budget(budget)
        normalized_pattern = _normalize_text_pattern(pattern)
        match_index = normalized_item_text.find(normalized_pattern)
        if match_index < 0:
            continue
        if _CALL_PATTERN_RE.search(normalized_pattern):
            return PricingVisibility.call_for_price, None
        if first_map_match is None:
            if same_length:
                display_text = item_text[match_index : match_index + len(normalized_pattern)]
            else:
                display_text = _slice_original_for_lower_span(
                    item_text,
                    match_index,
                    match_index + len(normalized_pattern),
                )
            first_map_match = (
                PricingVisibility.map if display_text else PricingVisibility.cart_only,
                display_text or None,
            )
    return first_map_match or (None, None)


def _check_budget(budget: RunBudget | None) -> None:
    if budget is not None:
        budget.check_deadline()


def _get_element_text(element: object) -> str:
    """Get text content from a Scrapling element."""
    return _clean_element_text(element_text_content(element))


def _clean_element_text(value: str) -> str:
    """Clean Scrapling element text: collapse whitespace, filter 'None' literals."""
    text = _WHITESPACE_RE.sub(" ", value).strip()
    if not text or text == "None":
        return ""
    return text


def _has_usable_stock_signal(value: Any) -> bool:
    """Return True when *value* contains non-empty raw selector output."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple):
        return any(isinstance(item, str) and item.strip() for item in value)
    return False


def _normalize_matchable_text(value: Any) -> str:
    if isinstance(value, str):
        return _clean_element_text(value)
    if isinstance(value, list | tuple):
        parts = [_clean_element_text(item) for item in value if isinstance(item, str)]
        return " ".join(part for part in parts if part)
    return ""


def _css_select(
    element: object,
    selector: str,
    *,
    xpath_cache: XPathCache | None = None,
) -> list[object]:
    """Run a CSS selector on an element, returning matched children."""
    try:
        fast = select_fast_lxml(
            element,
            selector,
            SelectorType.css,
            xpath_cache=xpath_cache,
            allow_adaptive_scope=True,
        )
        if fast is not None:
            return fast
        css_fn = getattr(element, "css", None)
        if css_fn is None:
            return []
        return cast(list[object], css_fn(selector))
    except Exception as exc:
        logger.debug(
            "Suppressing detection CSS selector failure "
            "query_sha256=%s exception_type=%s",
            hashlib.sha256(selector.encode("utf-8")).hexdigest(),
            type(exc).__name__,
        )
        return []
