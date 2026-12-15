"""MAP detection and stock status classification for scraped listings."""

from __future__ import annotations

import hashlib
import logging
import math
import re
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
    item_text: str | None = None
    normalized_item_text: str | None = None
    if _is_numeric_price(item_data.get("price")):
        vis, display_text = PricingVisibility.explicit, None
    elif map_config is None:
        vis, display_text = PricingVisibility.unknown, None
    else:
        if map_config.text_patterns:
            _check_budget(budget)
            item_text = _get_element_text(element)
            normalized_item_text = item_text.lower()
        vis, display_text = _detect_pricing_visibility_for_non_numeric(
            item_data,
            element,
            map_config,
            budget=budget,
            item_text=item_text,
            normalized_item_text=normalized_item_text,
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
        normalized_item_text=normalized_item_text,
        xpath_cache=xpath_cache,
    )


def detect_pricing_visibility(
    item_data: dict[str, Any],
    element: object,
    config: MapDetectionConfig | None,
    *,
    budget: RunBudget | None = None,
    item_text: str | None = None,
    normalized_item_text: str | None = None,
    xpath_cache: XPathCache | None = None,
) -> tuple[PricingVisibility, str | None]:
    """Classify a listing's pricing visibility.

    Parameters
    ----------
    item_data:
        Extracted field dict for one listing (must contain ``"price"`` key).
    element:
        Raw DOM element (Scrapling Adaptor) for CSS/text inspection.
    config:
        MAP detection config from the retailer YAML, or ``None``.

    Returns
    -------
    tuple[str, str | None]
        ``(pricing_visibility, display_price_text)``.
        ``display_price_text`` is non-null only when ``pricing_visibility == 'map'``.
    """
    if _is_numeric_price(item_data.get("price")):
        return (PricingVisibility.explicit, None)

    if config is None:
        return (PricingVisibility.unknown, None)

    return _detect_pricing_visibility_for_non_numeric(
        item_data,
        element,
        config,
        budget=budget,
        item_text=item_text,
        normalized_item_text=normalized_item_text,
        xpath_cache=xpath_cache,
    )


def _detect_pricing_visibility_for_non_numeric(
    item_data: dict[str, Any],
    element: object,
    config: MapDetectionConfig,
    *,
    budget: RunBudget | None = None,
    item_text: str | None = None,
    normalized_item_text: str | None = None,
    xpath_cache: XPathCache | None = None,
) -> tuple[PricingVisibility, str | None]:
    if config.text_patterns:
        if item_text is None:
            _check_budget(budget)
            item_text = _get_element_text(element)
        if normalized_item_text is None:
            normalized_item_text = item_text.lower()
        text_visibility, display_text = _match_map_text_patterns(
            item_text,
            config.text_patterns,
            budget=budget,
            normalized_item_text=normalized_item_text,
        )
        if text_visibility is not None:
            return (text_visibility, display_text)

    if config.css_selectors:
        css_matched, display_text = _match_map_css_selectors(
            element,
            config.css_selectors,
            budget=budget,
            xpath_cache=xpath_cache,
        )
        if css_matched:
            return (
                (PricingVisibility.map, display_text)
                if display_text
                else (PricingVisibility.cart_only, None)
            )

    if config.price_value_patterns and _match_map_price_value(
        item_data.get("price"),
        config.price_value_patterns,
        budget=budget,
    ):
        return (PricingVisibility.cart_only, None)

    return (PricingVisibility.missing, None)


# ---------------------------------------------------------------------------
# Stock status detection
# ---------------------------------------------------------------------------

# Priority order for stock status detection — most restrictive first.
_STOCK_PRIORITY = [
    StockStatus.out_of_stock,
    StockStatus.backorder,
    StockStatus.preorder,
    StockStatus.limited_stock,
    StockStatus.in_stock,
]


def detect_stock_status(
    item_data: dict[str, Any],
    element: object,
    config: StockDetectionConfig | None,
    *,
    budget: RunBudget | None = None,
    normalized_item_text: str | None = None,
    xpath_cache: XPathCache | None = None,
) -> StockStatus:
    """Classify a listing's stock status.

    Parameters
    ----------
    item_data:
        Extracted field dict. ``stock_signal`` is checked first as the raw
        availability text source before falling back to DOM text and CSS selectors.
    element:
        Raw DOM element for CSS/text inspection.
    config:
        Stock detection config from the retailer YAML, or ``None``.

    Returns
    -------
    str
        One of the six canonical ``stock_status`` values.
    """
    if config is None:
        return StockStatus.unknown

    extracted_signal_text = _normalize_stock_signal_text(item_data.get("stock_signal"))
    if extracted_signal_text:
        extracted_signal_normalized = extracted_signal_text.lower()
        for status in _STOCK_PRIORITY:
            _check_budget(budget)
            extracted_patterns: StockPatternConfig | None = getattr(config, status.value, None)
            if extracted_patterns is None or not extracted_patterns.text_patterns:
                continue
            if _stock_text_patterns_match(
                extracted_signal_normalized,
                extracted_patterns,
                budget=budget,
            ):
                return status

    for status in _STOCK_PRIORITY:
        _check_budget(budget)
        patterns: StockPatternConfig | None = getattr(config, status.value, None)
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


def _is_numeric_price(value: Any) -> bool:
    """Return True if *value* looks like an explicit numeric price or range."""
    if value is None:
        return False
    if isinstance(value, bool):
        return False
    if isinstance(value, int | float):
        return math.isfinite(value)
    s = _normalize_price_text(value)
    if not s:
        return False
    return _PRICE_RE.fullmatch(s) is not None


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
    normalized_item_text: str | None = None,
) -> tuple[PricingVisibility | None, str | None]:
    if normalized_item_text is None:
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


def _match_map_css_selectors(
    element: object,
    selectors: list[str],
    *,
    budget: RunBudget | None,
    xpath_cache: XPathCache | None = None,
) -> tuple[bool, str | None]:
    for selector in selectors:
        _check_budget(budget)
        hits = _css_select(element, selector, xpath_cache=xpath_cache)
        if not hits:
            continue
        return True, _first_non_empty_element_text(hits)
    return False, None


def _match_map_price_value(
    price_raw: Any,
    patterns: list[str],
    *,
    budget: RunBudget | None,
) -> bool:
    price_str = _normalize_price_text(price_raw)
    for pattern in patterns:
        _check_budget(budget)
        normalized_pattern = _WHITESPACE_RE.sub(" ", pattern).strip() if pattern else ""
        if normalized_pattern == price_str:
            return True
    return False


def _first_non_empty_element_text(elements: list[object]) -> str | None:
    for element in elements:
        element_text = _get_element_text(element)
        if element_text:
            return element_text
    return None


def _check_budget(budget: RunBudget | None) -> None:
    if budget is not None:
        budget.check_deadline()


def _get_element_text(element: object) -> str:
    """Get text content from a Scrapling element."""
    return _clean_element_text(element_text_content(element))


def _clean_element_text(value: object) -> str:
    """Clean Scrapling element text: collapse whitespace, filter 'None' literals."""
    if not isinstance(value, str):
        return ""
    text = _WHITESPACE_RE.sub(" ", value).strip()
    if not text or text == "None":
        return ""
    return text


def _normalize_price_text(value: Any) -> str:
    """Normalize extracted price values into comparable text for detection."""
    return _normalize_matchable_text(value)


def _has_usable_stock_signal(value: Any) -> bool:
    """Return True when *value* contains non-empty raw selector output."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple):
        return any(isinstance(item, str) and item.strip() for item in value)
    return False


def _normalize_stock_signal_text(value: Any) -> str:
    """Normalize raw extracted stock signal values into matchable text."""
    return _normalize_matchable_text(value)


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
