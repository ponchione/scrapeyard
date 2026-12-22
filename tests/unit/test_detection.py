"""Unit tests for MAP detection and stock status classification."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from scrapling import Adaptor

from scrapeyard.config.schema import MapDetectionConfig, StockDetectionConfig, StockPatternConfig
from scrapeyard.engine.detection import (
    detect_stock_status,
    enrich_item_detection,
)
from tests.factories import detect_pricing_visibility


def _mock_element(text: str = "", css_results: dict[str, list] | None = None):
    """Create a mock DOM element with .text and .css() support."""
    el = MagicMock()
    el.text = text
    _css = css_results or {}
    el.css.side_effect = lambda selector: _css.get(selector, [])
    return el


def _adaptor_element(html: str, selector: str):
    return Adaptor(html).css(selector)[0]


class TestDetectPricingVisibility:
    """Pricing visibility classification across explicit, unknown, call_for_price, map, cart_only, and missing."""

    @pytest.mark.parametrize(
        "item",
        [
            {"price": "29999"},
            {"price": "$299.99"},
            {"price": "$1,299.99"},
            {"price": "$ 299.99"},
            {"price": "USD 299.99"},
            {"price": "¥2999"},
            {"price": "299.99 ea"},
            {"price": ["$", "99.99"], "original_price": ["$", "259.99"]},
            {"price": ["From", "$", "99.99", "to", "$", "129.99"]},
            {"price": 0},
            {"price": 0.0},
        ],
    )
    def test_numeric_prices_return_explicit(self, item):
        assert detect_pricing_visibility(item, _mock_element(), None) == ("explicit", None)

    @pytest.mark.parametrize(
        ("price", "config", "el"),
        [
            (
                "$299.99",
                MapDetectionConfig(
                    text_patterns=["add to cart to see price"], css_selectors=[".map-message"]
                ),
                _mock_element(
                    text="Add to Cart to See Price $299.99",
                    css_results={".map-message": [_mock_element("MAP")]},
                ),
            ),
            (
                "0",
                MapDetectionConfig(text_patterns=["add to cart to see price"]),
                _mock_element(text="Add to Cart to See Price"),
            ),
            (
                "$0.00",
                MapDetectionConfig(price_value_patterns=["$0.00"]),
                _mock_element(text=""),
            ),
        ],
    )
    def test_explicit_price_overrides_map_detection_config(self, price, config, el):
        assert detect_pricing_visibility({"price": price}, el, config) == ("explicit", None)

    @pytest.mark.parametrize(
        "item",
        [
            {"price": None},
            {"price": ""},
            {"name": "Widget"},
            {"price": float("nan")},
            {"price": float("inf")},
            {"price": float("-inf")},
        ],
    )
    def test_missing_or_non_finite_price_without_config_returns_unknown(self, item):
        assert detect_pricing_visibility(item, _mock_element(), None) == ("unknown", None)

    @pytest.mark.parametrize(
        ("pattern", "text"),
        [
            ("call for price", "Call for Price"),
            ("CALL FOR PRICE", "call for price on this item"),
            ("please call us for pricing", "Please call us for pricing details"),
        ],
    )
    def test_call_for_price_patterns_match(self, pattern, text):
        config = MapDetectionConfig(text_patterns=[pattern])
        assert detect_pricing_visibility({"price": None}, _mock_element(text=text), config) == (
            "call_for_price",
            None,
        )

    @pytest.mark.parametrize("pattern", ["locally advertised price", "recall notice"])
    def test_call_inside_an_unrelated_word_is_normal_map_text(self, pattern):
        config = MapDetectionConfig(text_patterns=[pattern])
        assert detect_pricing_visibility(
            {"price": None}, _mock_element(text=pattern.title()), config
        ) == ("map", pattern.title())

    @pytest.mark.parametrize(
        ("item", "pattern", "dom_text"),
        [
            ({"price": None}, "add to cart to see price", "Add to Cart to See Price"),
            ({"price": None}, "price too low to advertise", "Price Too Low To Advertise"),
            ({"price": "MAP 0"}, "map 0", "MAP 0"),
            ({"price": "see price $0.00 in cart"}, "see price $0.00 in cart", "see price $0.00 in cart"),
        ],
    )
    def test_map_text_pattern_preserves_display_text_and_ignores_embedded_digits(
        self, item, pattern, dom_text
    ):
        config = MapDetectionConfig(text_patterns=[pattern])
        assert detect_pricing_visibility(item, _mock_element(text=dom_text), config) == (
            "map",
            dom_text,
        )

    def test_map_css_selector_captures_display_text(self):
        config = MapDetectionConfig(css_selectors=[".map-price-message"])
        el = _mock_element(
            text="Product XYZ",
            css_results={".map-price-message": [_mock_element(text="See Price In Cart")]},
        )
        assert detect_pricing_visibility({"price": None}, el, config) == ("map", "See Price In Cart")

    def test_real_adaptor_descendant_and_css_display_text(self):
        desc = _adaptor_element(
            '<div class="product"><span class="map-copy">Add to Cart to See Price</span></div>',
            ".product",
        )
        assert detect_pricing_visibility(
            {"price": None}, desc, MapDetectionConfig(text_patterns=["add to cart to see price"])
        ) == ("map", "Add to Cart to See Price")

        css_el = _adaptor_element(
            '<div class="map-message"><span>Add to Cart to See Price</span></div>',
            ".map-message",
        )
        assert detect_pricing_visibility(
            {"name": "Widget", "price": None},
            css_el,
            MapDetectionConfig(css_selectors=[".map-message"]),
        ) == ("map", "Add to Cart to See Price")

    @pytest.mark.parametrize(
        "markup",
        [
            "Call for price<span>SKU 123</span>",
            "<span>SKU 123</span>Call for price",
            "<span>SKU 123</span>Call for price<span>Details</span>",
        ],
    )
    def test_text_pattern_uses_all_mixed_content_on_real_adaptor(self, markup):
        el = _adaptor_element(f'<div class="product">{markup}</div>', ".product")
        config = MapDetectionConfig(text_patterns=["call for price"])
        assert detect_pricing_visibility({"price": None}, el, config) == ("call_for_price", None)

    @pytest.mark.parametrize(
        ("item", "config", "el"),
        [
            (
                {"price": None},
                MapDetectionConfig(css_selectors=["[data-map-restricted]"]),
                _mock_element(css_results={"[data-map-restricted]": [_mock_element(text="")]}),
            ),
            (
                {"price": "see in cart"},
                MapDetectionConfig(price_value_patterns=["see in cart"]),
                _mock_element(),
            ),
            (
                {"price": ""},
                MapDetectionConfig(price_value_patterns=[""]),
                _mock_element(),
            ),
            (
                {"price": ["see", "price", "in", "cart"]},
                MapDetectionConfig(price_value_patterns=["see price in cart"]),
                _mock_element(),
            ),
        ],
    )
    def test_cart_only_matches_without_display_text(self, item, config, el):
        assert detect_pricing_visibility(item, el, config) == ("cart_only", None)

    @pytest.mark.parametrize(
        "config",
        [
            MapDetectionConfig(
                text_patterns=["add to cart to see price"],
                css_selectors=[".map-message"],
                price_value_patterns=["$0.00"],
            ),
            MapDetectionConfig(),
        ],
    )
    def test_config_present_without_matches_returns_missing(self, config):
        assert detect_pricing_visibility(
            {"price": None}, _mock_element(text="Some unrelated product text"), config
        ) == ("missing", None)


class TestDetectStockStatus:
    """Stock status detection from text patterns, stock_signal, and CSS selectors."""

    def test_no_config_or_no_match_returns_unknown(self):
        assert detect_stock_status({}, _mock_element(), None) == "unknown"
        config = StockDetectionConfig(in_stock=StockPatternConfig(text_patterns=["in stock"]))
        assert detect_stock_status({}, _mock_element(text="Some unrelated text"), config) == "unknown"

    @pytest.mark.parametrize(
        ("field", "patterns", "text", "expected"),
        [
            ("in_stock", ["in stock"], "In Stock - Ships Free", "in_stock"),
            ("in_stock", ["IN STOCK"], "in stock", "in_stock"),
            ("out_of_stock", ["out of stock", "sold out"], "Currently Sold Out", "out_of_stock"),
            ("limited_stock", ["only", "low stock"], "Only 3 Left!", "limited_stock"),
            ("backorder", ["backorder"], "Available on Backorder", "backorder"),
            ("preorder", ["pre-order", "preorder"], "Pre-Order Now", "preorder"),
        ],
    )
    def test_text_patterns_classify_stock_levels(self, field, patterns, text, expected):
        config = StockDetectionConfig(**{field: StockPatternConfig(text_patterns=patterns)})
        assert detect_stock_status({}, _mock_element(text=text), config) == expected

    @pytest.mark.parametrize(
        ("field", "patterns", "signal", "expected"),
        [
            ("backorder", ["backorder"], "Available on Backorder", "backorder"),
            ("limited_stock", ["low stock"], ["Low Stock", "Ships Free"], "limited_stock"),
            ("limited_stock", ["low stock"], ("", "Low Stock", None, "None"), "limited_stock"),
        ],
    )
    def test_stock_signal_drives_classification_when_dom_text_is_blank(
        self, field, patterns, signal, expected
    ):
        config = StockDetectionConfig(**{field: StockPatternConfig(text_patterns=patterns)})
        assert detect_stock_status({"stock_signal": signal}, _mock_element(), config) == expected

    def test_css_selector_match_and_fallback_when_stock_signal_misses(self):
        config = StockDetectionConfig(
            in_stock=StockPatternConfig(css_selectors=[".in-stock-badge"])
        )
        el = _mock_element(css_results={".in-stock-badge": [_mock_element()]})
        assert detect_stock_status({}, el, config) == "in_stock"
        assert detect_stock_status({"stock_signal": "Ships Tomorrow"}, el, config) == "in_stock"

    def test_priority_out_of_stock_over_in_stock(self):
        config = StockDetectionConfig(
            in_stock=StockPatternConfig(text_patterns=["stock"]),
            out_of_stock=StockPatternConfig(text_patterns=["out of stock"]),
        )
        assert detect_stock_status({}, _mock_element(text="Out of Stock"), config) == "out_of_stock"

    @pytest.mark.parametrize(
        "markup",
        [
            '<span class="status">In Stock - Ships Free</span>',
            "In Stock<span>SKU 123</span>",
            "<span>SKU 123</span>In Stock",
            "<span>SKU 123</span>In Stock<span>Ships Free</span>",
        ],
    )
    def test_stock_detection_uses_descendant_and_mixed_content_on_real_adaptor(self, markup):
        el = _adaptor_element(f'<div class="availability">{markup}</div>', ".availability")
        config = StockDetectionConfig(in_stock=StockPatternConfig(text_patterns=["in stock"]))
        assert detect_stock_status({}, el, config) == "in_stock"


class TestEnrichItemDetection:
    """enrich_item_detection populates detection fields and legacy stock_signal."""

    def test_enriches_with_both_configs_explicit_price_and_no_configs(self):
        map_cfg = MapDetectionConfig(text_patterns=["add to cart to see price"])
        in_stock_cfg = StockDetectionConfig(in_stock=StockPatternConfig(text_patterns=["in stock"]))
        oos_cfg = StockDetectionConfig(
            out_of_stock=StockPatternConfig(text_patterns=["out of stock"])
        )

        item = {"name": "Widget", "price": None}
        enrich_item_detection(item, _mock_element("Add to Cart to See Price - In Stock"), map_cfg, in_stock_cfg)
        assert item["pricing_visibility"] == "map"
        assert item["display_price_text"] == "Add to Cart to See Price"
        assert item["stock_status"] == "in_stock"

        explicit = {"name": "Widget", "price": "$49.99"}
        enrich_item_detection(explicit, _mock_element("Out of Stock"), None, oos_cfg)
        assert explicit["pricing_visibility"] == "explicit"
        assert explicit["display_price_text"] is None
        assert explicit["stock_status"] == "out_of_stock"

        defaulted = {"name": "Widget", "price": "$10.00"}
        enrich_item_detection(defaulted, _mock_element(), None, None)
        assert defaulted["pricing_visibility"] == "explicit"
        assert defaulted["display_price_text"] is None
        assert defaulted["stock_status"] == "unknown"

    @pytest.mark.parametrize(
        ("extra_fields", "dom_text", "expected_signal"),
        [
            ({"stock_status": "In Stock"}, "In Stock", "In Stock"),
            ({"stock_signal": "   ", "stock_status": "In Stock"}, "In Stock", "In Stock"),
            ({"stock_status": "In Stock"}, "", "In Stock"),
            ({"stock_status": ["In Stock", "Ships Free"]}, "In Stock", ["In Stock", "Ships Free"]),
            ({"stock_status": ["In Stock", "Ships Free"]}, "", ["In Stock", "Ships Free"]),
        ],
    )
    def test_preserves_legacy_stock_status_as_stock_signal(
        self, extra_fields, dom_text, expected_signal
    ):
        stock_cfg = StockDetectionConfig(in_stock=StockPatternConfig(text_patterns=["in stock"]))
        item = {"name": "Widget", "price": None, **extra_fields}
        enrich_item_detection(item, _mock_element(text=dom_text), None, stock_cfg)
        assert item["stock_signal"] == expected_signal
        assert item["stock_status"] == "in_stock"

    @pytest.mark.parametrize(
        "raw_stock",
        [None, "", "   ", [], ["", "   "], ["   "], ()],
    )
    def test_does_not_invent_stock_signal_when_legacy_raw_value_is_empty(self, raw_stock):
        stock_cfg = StockDetectionConfig(in_stock=StockPatternConfig(text_patterns=["in stock"]))
        item = {"name": "Widget", "price": None, "stock_status": raw_stock}
        enrich_item_detection(item, _mock_element(text="In Stock"), None, stock_cfg)
        assert "stock_signal" not in item
        assert item["stock_status"] == "in_stock"
