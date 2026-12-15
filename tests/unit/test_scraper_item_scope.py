"""Tests for item-scoped extraction in scrape_target."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from scrapeyard.config.schema import (
    FetcherType,
    RetryConfig,
    StockDetectionConfig,
    StockPatternConfig,
    TargetConfig,
)
from scrapeyard.engine.scraper import scrape_target


class _Node:
    def __init__(self, *, text: str = "", css_map: dict[str, list[object]] | None = None) -> None:
        self.text = text
        self._css_map = css_map or {}
        self.attrib: dict[str, str] = {}

    def css(self, query: str) -> list[object]:
        return self._css_map.get(query, [])

    def xpath(self, query: str) -> list[object]:
        return []


def _card(title: str, price: str, *, text: str) -> _Node:
    return _Node(
        text=text,
        css_map={
            ".title": [_Node(text=title)],
            ".price": [_Node(text=price)],
            ".stock": [_Node(text="In Stock")],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cards", "stock_field", "expected_names_prices"),
    [
        (
            [
                _card("A", "$10", text="A $10 In Stock"),
                _card("B", "$20", text="B $20 In Stock"),
            ],
            "stock_signal",
            [("A", "$10"), ("B", "$20")],
        ),
        (
            [_card("A", "$10", text="A $10 In Stock")],
            "stock_status",
            [("A", "$10")],
        ),
        (
            [_card("A", "$10", text="")],
            "stock_signal",
            [("A", "$10")],
        ),
    ],
    ids=["flattens-multiple-cards", "legacy-stock-status-selector", "blank-item-text"],
)
async def test_scrape_target_item_scoped_extraction(
    tmp_path, cards, stock_field, expected_names_prices
):
    page = _Node(css_map={".product-card": cards})
    page.status = 200
    target = TargetConfig(
        url="https://example.com/products",
        fetcher=FetcherType.basic,
        item_selector=".product-card",
        selectors={"name": ".title", "price": ".price", stock_field: ".stock"},
        stock_detection=StockDetectionConfig(
            in_stock=StockPatternConfig(text_patterns=["in stock"])
        ),
    )

    with patch("scrapeyard.engine.scraper.fetch_basic_response", AsyncMock(return_value=page)):
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=1),
            adaptive_dir=str(tmp_path),
        )

    assert result.status == "success"
    assert result.pages_scraped == 1
    assert result.data == [
        {
            "name": name,
            "price": price,
            "stock_signal": "In Stock",
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "in_stock",
        }
        for name, price in expected_names_prices
    ]
