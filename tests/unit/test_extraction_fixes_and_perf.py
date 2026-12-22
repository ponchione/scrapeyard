"""Regression and performance tests for extraction, config, transforms, detection, and pagination."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import scrapling.parser
from lxml import etree, html as lxml_html  # type: ignore[import-untyped]
from scrapling.engines.toolbelt.custom import Response

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.config import loader as loader_module, schema as schema_module
from scrapeyard.config.loader import load_config
from scrapeyard.config.schema import (
    MapDetectionConfig,
    PageCacheMode,
    RetryConfig,
    SelectorLong,
    StockDetectionConfig,
    StockPatternConfig,
    TargetConfig,
)
from scrapeyard.config.transforms import (
    TransformOutputLimitError,
    apply_transforms,
    checked_selector_value_size,
    parse_transform,
    parse_transform_pipeline,
    split_transform_pipeline,
)
from scrapeyard.engine import (
    detection as detection_module,
    scraper as scraper_module,
    selectors as selectors_module,
)
from scrapeyard.engine.adaptive_diagnostics import missing_adaptive_selectors
from scrapeyard.engine.detection import (
    detect_pricing_visibility,
    detect_stock_status,
    enrich_item_detection,
)
from scrapeyard.engine.dom_text import element_text_content
from scrapeyard.engine.page_cache import PageCache, activate_page_cache
from scrapeyard.engine.pagination import paginate_target, resolve_href
from scrapeyard.engine.scrape_models import (
    ClickSnapshot,
    TargetResult,
)
from scrapeyard.engine.scraper import scrape_target
from scrapeyard.engine.selectors import (
    SelectorExecutionError,
    count_selector_matches_strict,
    extract_selectors_strict,
    select_items_strict,
)
from scrapeyard.engine.url_guard import ResolvedPublicURL
from scrapeyard.models.job import ErrorType
from tests.factories import make_html_response


def _site_packages_adaptive_db() -> Path:
    return Path(os.path.dirname(scrapling.parser.__file__)) / "elements_storage.db"


def _cleanup_site_packages_db() -> None:
    base = str(_site_packages_adaptive_db())
    for suffix in ("", "-wal", "-shm"):
        Path(base + suffix).unlink(missing_ok=True)


# --- BUG-1 / BUG-2 / BUG-3 / BUG-4 / PERF-5: Transforms ---


@pytest.mark.parametrize(
    "pattern",
    [
        "# [\n(?-x)[](?x)]",
        "(?x)# [\n(?-x)[](?x)]",
        "# [\n(?-x)[](?xi)]",
    ],
)
def test_bug1_oscillating_inline_flags_terminate(pattern: str) -> None:
    try:
        fn = parse_transform(f'extract("{pattern}")')
    except ValueError:
        return
    assert isinstance(fn("sample"), str)


def test_bug2_split_transform_pipeline_handles_quotes_in_colon_regex() -> None:
    assert split_transform_pipeline('extract:([^"]+)') == ['extract:([^"]+)']
    assert split_transform_pipeline('extract:("[^"]+") | trim') == [
        'extract:("[^"]+")',
        "trim",
    ]
    assert split_transform_pipeline('regex:("[^"]+"):X | lowercase') == [
        'regex:("[^"]+"):X',
        "lowercase",
    ]

    quoted_pipeline = parse_transform_pipeline('extract:("[^"]+") | trim')
    assert apply_transforms('say "hello" now', quoted_pipeline) == '"hello"'

    unquoted_pipeline = parse_transform_pipeline('extract:([^"]+) | trim')
    assert apply_transforms('  hello "world" ', unquoted_pipeline) == "hello"

    # Function-call syntax still respects quoted pipes and rejects unterminated quotes.
    assert split_transform_pipeline('append("a|b") | trim') == ['append("a|b")', "trim"]
    with pytest.raises(ValueError, match="Unbalanced quote"):
        split_transform_pipeline('append("unterminated) | trim')


def test_bug3_regex_reverse_flag_replacement_order_and_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parse_transform(r'regex("(?r)\d+", "<\g<0>>")')("foo 12 bar 345 baz") == (
        "foo <12> bar <345> baz"
    )
    assert parse_transform('regex("(?r)a", "XY")')("abaca") == "XYbXYcXY"
    assert parse_transform('regex("(?r)", "-")')("ab") == "-a-b-"

    monkeypatch.setattr(
        "scrapeyard.config.transforms.get_settings",
        lambda: SimpleNamespace(
            transform_regex_max_pattern_bytes=2048,
            transform_regex_timeout_seconds=0.1,
            transform_max_value_bytes=1024,
        ),
    )
    fn = parse_transform('regex("(?r)a", "' + ("x" * 300) + '")')
    with pytest.raises(TransformOutputLimitError, match="exceeds 1024 UTF-8 bytes"):
        fn("aaaa")


def test_bug4_function_syntax_supports_multiline_arguments() -> None:
    assert parse_transform('replace("\n", " ")')("line1\nline2") == "line1 line2"
    assert parse_transform('extract("(?x)\n  (\\d+\\.\\d+)\n")')("price 12.34") == "12.34"
    pipeline = parse_transform_pipeline('replace("\n", "-") | uppercase')
    assert apply_transforms("a\nb", pipeline) == "A-B"


def test_perf5_transforms_ascii_fast_path_and_single_pipeline_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert checked_selector_value_size("hello", limit=10) == 5
    assert checked_selector_value_size("é" * 5, limit=10) == 10
    with pytest.raises(TransformOutputLimitError):
        checked_selector_value_size("hello!", limit=5)
    with pytest.raises(TransformOutputLimitError):
        checked_selector_value_size("é" * 6, limit=10)

    monkeypatch.setattr(
        "scrapeyard.config.transforms.get_settings",
        lambda: SimpleNamespace(
            transform_max_value_bytes=1024,
            transform_max_pipeline_steps=32,
            transform_regex_max_pattern_bytes=2048,
            transform_regex_timeout_seconds=0.1,
        ),
    )

    # Direct remove call still enforces input size limit.
    remove_fn = parse_transform("remove:$")
    with pytest.raises(TransformOutputLimitError):
        remove_fn("x" * 1025)
    assert remove_fn("$12.99") == "12.99"

    # Non-growing ASCII pipeline checks input size once on entry, not per step.
    from scrapeyard.config import transforms as transforms_module

    size_calls = 0
    real_check = transforms_module.checked_selector_value_size

    def counting_check(value: str, *, limit: int | None = None) -> int:
        nonlocal size_calls
        size_calls += 1
        return real_check(value, limit=limit)

    monkeypatch.setattr(transforms_module, "checked_selector_value_size", counting_check)
    pipeline = parse_transform_pipeline('trim | remove("$") | remove(",") | lowercase')
    assert apply_transforms("  $1,234.56 USD ", pipeline) == "1234.56 usd"
    assert size_calls == 1

    # Non-ASCII case expansion still enforces the UTF-8 byte ceiling.
    monkeypatch.setattr(
        "scrapeyard.config.transforms.get_settings",
        lambda: SimpleNamespace(transform_max_value_bytes=500),
    )
    upper = parse_transform("uppercase")
    # "ΐ" is 2 UTF-8 bytes lowercased, 6 UTF-8 bytes uppercased ("Ϊ́").
    with pytest.raises(TransformOutputLimitError):
        upper("ΐ" * 200)
    with pytest.raises(TransformOutputLimitError):
        apply_transforms("ΐ" * 200, [upper])


# --- PERF-6: Config schema & loader ---


def test_perf6_schema_caches_boolean_numeric_reflection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_get_args = schema_module.get_args

    def counting_get_args(annotation: object) -> tuple[object, ...]:
        nonlocal calls
        calls += 1
        return real_get_args(annotation)

    monkeypatch.setattr(schema_module, "get_args", counting_get_args)

    # Non-bool/non-list fields should not invoke get_args at all.
    for index in range(10):
        TargetConfig(
            url=f"https://example.com/{index}",
            selectors={"title": "h1"},
        )
    assert calls == 0

    # Boolean/list fields cache their reflection per (model_cls, field_name).
    TargetConfig.model_validate(
        {
            "url": "https://example.com/a",
            "selectors": {"title": "h1"},
            "map_detection": {"text_patterns": ["see price"]},
        }
    )
    first_count = calls
    for _ in range(10):
        TargetConfig.model_validate(
            {
                "url": "https://example.com/b",
                "selectors": {"title": "h1"},
                "map_detection": {"text_patterns": ["see price"]},
            }
        )
    assert calls == first_count


def test_perf6_loader_skips_secret_deep_copy_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls = 0
    real_resolve = loader_module._resolve_secret_references

    def counting_resolve(value: Any, resolved_secrets: dict[str, str]) -> Any:
        nonlocal resolve_calls
        resolve_calls += 1
        return real_resolve(value, resolved_secrets)

    monkeypatch.setattr(loader_module, "_resolve_secret_references", counting_resolve)

    cfg = load_config(
        """
project: demo
name: no-secrets
target:
  url: https://example.com
  selectors:
    title: h1
"""
    )
    assert cfg.project == "demo"
    assert resolve_calls == 0


# --- PERF-4: dom_text ---


def test_perf4_dom_text_handles_raw_lxml_elements_directly() -> None:
    root = lxml_html.fromstring(
        '<div class="card">Before <span>Mid <em>Deep</em></span>'
        "<script>bad()</script><style>.x{}</style> After</div>"
    )
    assert element_text_content(root) == "Before Mid Deep After"
    assert element_text_content(root.find("span")) == "Mid Deep"
    assert element_text_content(root.find("script")) == ""
    assert element_text_content(root.find("style")) == ""

    # Leaf fast-path and empty leaf.
    leaf = lxml_html.fromstring("<p>Leaf text</p>")
    assert element_text_content(leaf) == "Leaf text"
    empty = lxml_html.fromstring("<p></p>")
    assert element_text_content(empty) == ""

    # Namespaced XML script element is excluded.
    ns_root = etree.fromstring(
        b'<div xmlns="http://www.w3.org/1999/xhtml">Keep<script>skip()</script>Tail</div>'
    )
    assert element_text_content(ns_root) == "KeepTail"

    # _ElementUnicodeResult is returned as plain str, not holding a tree ref.
    text_node = leaf.xpath("text()")[0]
    extracted = element_text_content(text_node)
    assert extracted == "Leaf text"
    assert type(extracted) is str


# --- BUG-5 & PERF-3 & PERF-5: Selectors ---


@pytest.mark.asyncio
async def test_bug5_adaptive_relocation_end_to_end_without_site_packages_db_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cleanup_site_packages_db()
    adaptive_dir = tmp_path / "adaptive"

    html_v1 = (
        "<html><body>"
        '<div class="product" data-sku="A1">'
        '<h2 class="title">Widget Alpha</h2>'
        '<span class="price">$19.99</span>'
        '<span class="badge-in">In Stock</span>'
        "</div>"
        "</body></html>"
    )
    html_v2 = (
        "<html><body>"
        '<div class="card" data-sku="A1">'
        '<h2 class="heading">Widget Alpha v2</h2>'
        '<span class="cost">$24.99</span>'
        '<span class="badge-in">In Stock</span>'
        "</div>"
        "</body></html>"
    )
    pages = iter([html_v1, html_v2])

    async def fake_fetch(_fetcher_cls: Any, url: str, call_kwargs: dict[str, Any], **_opts: Any) -> Response:
        custom_config = call_kwargs.get("custom_config") or {}
        return Response(
            url=url,
            text=next(pages),
            body=b"",
            status=200,
            reason="OK",
            cookies={},
            headers={"content-type": "text/html"},
            request_headers={},
            encoding="",
            **custom_config,
        )

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/products",
            "item_selector": ".product",
            "selectors": {"title": ".title", "price": ".price"},
            "stock_detection": {"in_stock": {"css_selectors": [".badge-in"]}},
        }
    )

    first = await scrape_target(
        target,
        adaptive=True,
        retry=RetryConfig(max_attempts=1),
        adaptive_dir=str(adaptive_dir),
    )
    assert first.is_success
    assert first.data == [
        {
            "title": "Widget Alpha",
            "price": "$19.99",
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "in_stock",
        }
    ]
    assert (adaptive_dir / "scrapling.db").exists()
    assert not _site_packages_adaptive_db().exists()

    second = await scrape_target(
        target,
        adaptive=True,
        retry=RetryConfig(max_attempts=1),
        adaptive_dir=str(adaptive_dir),
    )
    assert second.is_success
    assert second.data == [
        {
            "title": "Widget Alpha v2",
            "price": "$24.99",
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "in_stock",
        }
    ]
    assert second.debug is not None
    # _selector_debug uses direct matching only (no adaptive relocation), so renamed selectors
    # report 0 direct matches while extraction still relocates the elements cleanly.
    assert second.debug["item_selector_count"] == 0
    assert second.debug["selector_counts"] == {"title": 0, "price": 0}
    assert not _site_packages_adaptive_db().exists()

    # Relocation must not overwrite the original saved fingerprints in scrapling.db.
    probe = Response(
        url="https://shop.example.test/products",
        text="<html><body></body></html>",
        body=b"",
        status=200,
        reason="OK",
        cookies={},
        headers={"content-type": "text/html"},
        request_headers={},
        encoding="",
        auto_match=True,
        storage_args={
            "storage_file": str(adaptive_dir / "scrapling.db"),
            "url": "https://shop.example.test/",
        },
    )
    assert probe.retrieve(".product")["attributes"]["class"] == "product"
    assert probe.retrieve("title")["attributes"]["class"] == "title"
    assert probe.retrieve("price")["attributes"]["class"] == "price"


def test_bug5_count_selector_matches_does_not_save_adaptive_fingerprints(
    tmp_path: Path,
) -> None:
    _cleanup_site_packages_db()
    db_path = tmp_path / "scrapling.db"
    cfg = {
        "auto_match": True,
        "storage_args": {"storage_file": str(db_path), "url": "https://example.com/"},
    }
    page = Response(
        url="https://example.com/p",
        text='<html><body><h1 class="title">Hello</h1></body></html>',
        body=b"",
        status=200,
        reason="OK",
        cookies={},
        headers={},
        request_headers={},
        encoding="",
        **cfg,
    )
    assert count_selector_matches_strict(page, ".title", field_name="title") == 1
    assert page.retrieve("title") is None
    assert not _site_packages_adaptive_db().exists()

    # Empty document after a saved fingerprint must not crash with IndexError.
    assert extract_selectors_strict(page, {"title": ".title"}) == {"title": "Hello"}
    assert page.retrieve("title") is not None

    empty_page = Response(
        url="https://example.com/p",
        text="",
        body=b"",
        status=200,
        reason="OK",
        cookies={},
        headers={},
        request_headers={},
        encoding="",
        **cfg,
    )
    assert extract_selectors_strict(empty_page, {"title": ".title"}) == {"title": None}
    assert not _site_packages_adaptive_db().exists()


@pytest.mark.asyncio
async def test_perf3_compiled_xpath_cached_across_items_and_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cards_p1 = "".join(
        f'<div class="card"><h2 class="t">Item {i}</h2><span class="p">${i}.99</span>'
        '<span class="in-stock">OK</span></div>'
        for i in range(1, 6)
    )
    cards_p2 = "".join(
        f'<div class="card"><h2 class="t">Item {i}</h2><span class="p">${i}.99</span>'
        '<span class="in-stock">OK</span></div>'
        for i in range(6, 11)
    )
    page1 = make_html_response(
        "https://shop.example.test/p1",
        f'<html><body>{cards_p1}<a class="next" href="/p2">Next</a></body></html>',
    )
    page2 = make_html_response(
        "https://shop.example.test/p2",
        f"<html><body>{cards_p2}</body></html>",
    )
    responses = iter([page1, page2])

    async def fake_fetch(*_args: Any, **_kwargs: Any) -> Response:
        return next(responses)

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)
    monkeypatch.setattr(
        "scrapeyard.engine.pagination._pagination_url_is_safe",
        AsyncMock(return_value=True),
    )

    compiled_queries: list[str] = []
    real_xpath = selectors_module.etree.XPath

    def spy_xpath(expr: str, *args: Any, **kwargs: Any) -> Any:
        compiled_queries.append(expr)
        return real_xpath(expr, *args, **kwargs)

    monkeypatch.setattr(selectors_module.etree, "XPath", spy_xpath)

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/p1",
            "item_selector": ".card",
            "selectors": {"title": ".t::text", "price": ".p"},
            "stock_detection": {"in_stock": {"css_selectors": [".in-stock"]}},
            "pagination": {"next": "a.next", "max_pages": 3},
        }
    )

    result = await scrape_target(target, adaptive=False, retry=RetryConfig(max_attempts=1))
    assert result.is_success
    assert len(result.data) == 10
    assert all(row["stock_status"] == "in_stock" for row in result.data)
    # Without caching, 10 items x 3 selectors = 30 compilations; with per-target cache,
    # each extraction/detection selector compiles once (plus _selector_debug and pagination).
    assert len(compiled_queries) <= 10


def test_perf3_invalid_selectors_preserve_selector_syntax_error_type() -> None:
    page = make_html_response("https://example.com", "<html><body><h1>Hi</h1></body></html>")

    with pytest.raises(SelectorExecutionError) as css_exc:
        extract_selectors_strict(page, {"bad": "[broken"})
    assert css_exc.value.debug["exception_type"] == "SelectorSyntaxError"

    with pytest.raises(SelectorExecutionError) as xpath_exc:
        extract_selectors_strict(
            page,
            {"bad": SelectorLong(query="//*[", type="xpath")},
        )
    assert xpath_exc.value.debug["exception_type"] == "SelectorSyntaxError"


def test_perf5_extract_selectors_skips_json_sizing_without_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_size = selectors_module._json_string_serialized_size

    def counting_size(value: str) -> int:
        nonlocal calls
        calls += 1
        return real_size(value)

    monkeypatch.setattr(selectors_module, "_json_string_serialized_size", counting_size)
    page = make_html_response("https://example.com", "<html><body><h1>Hello</h1></body></html>")

    assert extract_selectors_strict(page, {"title": "h1"}) == {"title": "Hello"}
    assert calls == 0

    # With a budget and multiple items, each field key is sized once per page (not per item).
    cards = "".join(f'<div class="card"><h1>Item {i}</h1></div>' for i in range(5))
    multi_page = make_html_response("https://example.com", f"<html><body>{cards}</body></html>")
    budget = RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=10_000,
        max_extracted_records=100,
        max_serialized_result_bytes=10_000,
        max_browser_debug_bytes=10_000,
    )
    target = TargetConfig.model_validate(
        {
            "url": "https://example.com",
            "item_selector": ".card",
            "selectors": {"title": "h1", "missing": ".none"},
        }
    )
    rows = scraper_module._extract_page_data(multi_page, target, budget=budget)
    assert len(rows) == 5
    # 2 key sizes precomputed once + 5 matched title values = 7 total (instead of 2*5 + 5 = 15).
    assert calls == 7


# --- BUG-8, ACC-2, ACC-3, PERF-2: Detection ---


def test_bug8_unicode_length_changing_lowercase_preserves_display_price_text() -> None:
    config = MapDetectionConfig(text_patterns=["add to cart to see price", "see price"])

    vis, display = detect_pricing_visibility(
        {"price": None},
        SimpleNamespace(text="İndirim Add to Cart to See Price"),
        config,
    )
    assert vis == "map"
    assert display == "Add to Cart to See Price"

    # Many leading 'İ' chars previously pushed slice past len(item_text), flipping map -> cart_only.
    vis2, display2 = detect_pricing_visibility(
        {"price": None},
        SimpleNamespace(text=("İ" * 50) + " See Price"),
        config,
    )
    assert vis2 == "map"
    assert display2 == "See Price"

    # Pattern itself containing 'İ' still maps back to original text cleanly.
    config_tr = MapDetectionConfig(text_patterns=["İstanbul MAP"])
    vis3, display3 = detect_pricing_visibility(
        {"price": None},
        SimpleNamespace(text="İstanbul MAP Price"),
        config_tr,
    )
    assert vis3 == "map"
    assert display3 == "İstanbul MAP"


def test_acc2_detection_collapses_multiline_and_nbsp_whitespace() -> None:
    html = (
        '<div class="item">'
        "<span>Add\n\t  to&nbsp;Cart\n  to See Price</span>"
        "<span>In&nbsp;\n\tStock</span>"
        "</div>"
    )
    el = make_html_response("https://example.com", html).css(".item")[0]
    map_cfg = MapDetectionConfig(text_patterns=["add   to\tcart to see price"])
    stock_cfg = StockDetectionConfig(
        in_stock=StockPatternConfig(text_patterns=["in  stock"]),
    )

    item: dict[str, Any] = {"price": None}
    enrich_item_detection(item, el, map_cfg, stock_cfg)
    assert item["pricing_visibility"] == "map"
    assert item["display_price_text"] == "Add to Cart to See Price"
    assert item["stock_status"] == "in_stock"


@pytest.mark.parametrize(
    "price",
    [
        "$0.00",
        "USD $299.99",
        "US$299.99",
        "CA$1,299.99",
        "$299.99 USD",
        "299.99 USD",
        "EUR €49.99",
        "$100\u2013$200",
        "$100 \u2014 $200",
        "$100\u2212$200",
        "From $99.99 \u2013 $129.99 USD",
        "USD $100 - USD $200 ea",
    ],
)
def test_acc3_numeric_price_matches_unicode_dashes_and_currency_pairs(price: str) -> None:
    vis, display = detect_pricing_visibility({"price": price}, SimpleNamespace(text=""), None)
    assert vis == "explicit"
    assert display is None


def test_perf2_detection_lazily_extracts_dom_text_only_when_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_extract = detection_module.element_text_content

    def counting_extract(element: object) -> str:
        nonlocal calls
        calls += 1
        return real_extract(element)

    monkeypatch.setattr(detection_module, "element_text_content", counting_extract)

    # 1. Explicit numeric price + stock_signal match -> 0 DOM text extractions.
    el = SimpleNamespace(text="Ignored DOM text", css=lambda _s: [])
    item1: dict[str, Any] = {"price": "$49.99", "stock_signal": "In Stock"}
    enrich_item_detection(
        item1,
        el,
        MapDetectionConfig(text_patterns=["add to cart"]),
        StockDetectionConfig(in_stock=StockPatternConfig(text_patterns=["in stock"])),
    )
    assert item1["pricing_visibility"] == "explicit"
    assert item1["stock_status"] == "in_stock"
    assert calls == 0

    # 2. CSS-only MAP and CSS-only stock detection -> 0 DOM text extractions on root item.
    badge = SimpleNamespace(text="")
    el2 = SimpleNamespace(
        text="Should not be read",
        css=lambda s: [badge] if s in (".oos", ".map-badge") else [],
    )
    item2: dict[str, Any] = {"price": None}
    enrich_item_detection(
        item2,
        el2,
        MapDetectionConfig(css_selectors=[".map-badge"]),
        StockDetectionConfig(out_of_stock=StockPatternConfig(css_selectors=[".oos"])),
    )
    assert item2["pricing_visibility"] == "cart_only"
    assert item2["stock_status"] == "out_of_stock"
    # Only the matched `.map-badge` child was checked for display text (1 call), never the root item.
    assert calls == 1

    # 3. Stock CSS-only with no MAP text -> 0 DOM text extractions.
    calls = 0
    assert (
        detect_stock_status(
            {},
            el2,
            StockDetectionConfig(out_of_stock=StockPatternConfig(css_selectors=[".oos"])),
        )
        == "out_of_stock"
    )
    assert calls == 0


# --- ACC-1 & ACC-4: Pagination ---


def test_acc1_resolve_href_handles_strings_and_ascii_whitespace() -> None:
    assert resolve_href("  /page-2\r\n\t ", "https://example.com/list") == (
        "https://example.com/page-2"
    )
    assert resolve_href(" \t\n\r\f ", "https://example.com/list") is None
    assert resolve_href(SimpleNamespace(attrib={"href": "  ?page=3\n"}), "https://example.com/a") == (
        "https://example.com/a?page=3"
    )
    assert resolve_href(SimpleNamespace(attrib={"href": "   "}), "https://example.com/a") is None

    page = make_html_response(
        "https://example.com/list",
        '<html><body><a class="next" href="  /list?page=2\n">Next</a></body></html>',
    )
    css_attr = selectors_module.select_elements_strict(
        page, "a.next::attr(href)", operation="select_pagination_next"
    )
    assert resolve_href(css_attr[0], "https://example.com/list") == "https://example.com/list?page=2"

    xpath_attr = selectors_module.select_elements_strict(
        page,
        SelectorLong(query="//a[@class='next']/@href", type="xpath"),
        operation="select_pagination_next",
    )
    assert (
        resolve_href(xpath_attr[0], "https://example.com/list") == "https://example.com/list?page=2"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("next_href", "expected_reason"),
    [
        ("#top", "repeated_url"),
        ("/page-1", "repeated_url"),
        ("javascript:void(0)", "unsafe_next_url"),
        ("http://127.0.0.1/page-2", "unsafe_next_url"),
        ("/page-2", "max_pages"),
    ],
)
async def test_acc4_paginate_target_checks_safety_and_repeats_before_max_pages(
    next_href: str,
    expected_reason: str,
) -> None:
    target = TargetConfig.model_validate(
        {
            "url": "https://example.com/page-1",
            "selectors": {"title": "h1"},
            "pagination": {"next": "a.next", "max_pages": 1},
        }
    )
    page = make_html_response(
        target.url,
        f'<html><body><h1>P1</h1><a class="next" href="{next_href}">Next</a></body></html>',
    )
    result = TargetResult(
        url=target.url,
        status="success",
        data=[{"title": "P1"}],
        pages_scraped=1,
        debug={"final_url": target.url},
    )
    fetch = AsyncMock()
    await paginate_target(
        page=page,
        target=target,
        result=result,
        fetch_target_page=fetch,
        extract_page_data=MagicMock(),
        retry_handler=MagicMock(),
        fetcher_cls=object(),
        adaptive=False,
        retryable_status=set(),
        adaptive_dir="/tmp/adaptive",
        proxy_url=None,
        artifacts_dir=None,
    )
    fetch.assert_not_awaited()
    assert result.pagination_stop_reason == expected_reason


# --- PERF-8: Adaptive diagnostics ---


def test_perf8_missing_adaptive_selectors_short_circuits() -> None:
    target = TargetConfig(
        url="https://example.com",
        selectors={"title": "h1", "missing": ".none"},
    )
    reads: list[tuple[int, str]] = []

    class _TrackingRow(dict[str, Any]):
        def __init__(self, idx: int, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._idx = idx

        def get(self, key: str, default: Any = None) -> Any:
            reads.append((self._idx, key))
            return super().get(key, default)

    rows = [_TrackingRow(i, title=f"Item {i}", missing=None) for i in range(10)]
    assert missing_adaptive_selectors(target, rows) == ["missing"]
    title_reads = [idx for idx, key in reads if key == "title"]
    assert title_reads == [0]


# --- BUG-6, BUG-7, PERF-1, PERF-7: Scraper & Scrape models ---


@pytest.mark.asyncio
async def test_bug6_click_replay_caps_max_pages_and_folds_earliest_recorded_at(
    tmp_path: Path,
) -> None:
    url = "https://shop.example.test/list"
    cache = PageCache.for_project(PageCacheMode.record, str(tmp_path / "cache"), "demo")

    def _store_with_timestamp(click_index: int, html: str, timestamp: str, click_meta: dict[str, Any] | None = None) -> None:
        cache.store(
            url,
            "dynamic",
            html=html,
            final_url=url,
            status=200,
            content_type="text/html; charset=utf-8",
            click_index=click_index,
            click_pagination=click_meta,
        )
        _, meta_path = cache._paths(url, "dynamic", click_index)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["recorded_at"] = timestamp
        meta_path.write_text(json.dumps(meta, sort_keys=True), encoding="utf-8")

    _store_with_timestamp(
        0,
        "<html><body><div class='card'><h2>P1</h2></div></body></html>",
        "2026-06-02T12:00:00+00:00",
        {"pages": 3, "stop_reason": "exhausted"},
    )
    _store_with_timestamp(
        1,
        "<html><body><div class='card'><h2>P2</h2></div></body></html>",
        "2026-06-01T08:00:00+00:00",
    )
    _store_with_timestamp(
        2,
        "<html><body><div class='card'><h2>P3</h2></div></body></html>",
        "2026-06-03T08:00:00+00:00",
    )
    _store_with_timestamp(
        3,
        "<html><body><div class='card'><h2>P4</h2></div></body></html>",
        "2026-05-01T08:00:00+00:00",
    )

    replay = PageCache(mode=PageCacheMode.replay, root=cache.root)
    target_cap2 = TargetConfig.model_validate(
        {
            "url": url,
            "fetcher": "dynamic",
            "item_selector": ".card",
            "selectors": {"name": "h2::text"},
            "pagination": {"mode": "click", "next": "button.next", "max_pages": 2},
        }
    )
    with activate_page_cache(replay):
        res2 = await scrape_target(
            target_cap2,
            adaptive=False,
            retry=RetryConfig(max_attempts=1),
            adaptive_dir=str(tmp_path / "adaptive"),
        )
    assert res2.is_success
    assert [row["name"] for row in res2.data] == ["P1", "P2"]
    assert res2.pages_scraped == 2
    assert res2.pagination_stop_reason == "max_pages"
    assert res2.recorded_at == "2026-06-01T08:00:00+00:00"
    assert res2.debug is not None
    assert res2.debug["page_cache"]["recorded_at"] == "2026-06-01T08:00:00+00:00"

    target_cap1 = target_cap2.model_copy(
        update={"pagination": target_cap2.pagination.model_copy(update={"max_pages": 1})}
    )
    with activate_page_cache(replay):
        res1 = await scrape_target(
            target_cap1,
            adaptive=False,
            retry=RetryConfig(max_attempts=1),
            adaptive_dir=str(tmp_path / "adaptive"),
        )
    assert res1.is_success
    assert [row["name"] for row in res1.data] == ["P1"]
    assert res1.pages_scraped == 1
    assert res1.pagination_stop_reason == "max_pages"
    assert res1.recorded_at == "2026-06-02T12:00:00+00:00"

    # Missing snapshot 1 under max_pages=2 must keep cache_miss rather than max_pages.
    _, meta1 = cache._paths(url, "dynamic", 1)
    meta1.unlink()
    with activate_page_cache(replay):
        res_miss = await scrape_target(
            target_cap2,
            adaptive=False,
            retry=RetryConfig(max_attempts=1),
            adaptive_dir=str(tmp_path / "adaptive"),
        )
    assert res_miss.is_success
    assert [row["name"] for row in res_miss.data] == ["P1"]
    assert res_miss.pagination_stop_reason == "cache_miss"


@pytest.mark.asyncio
async def test_bug7_scrape_exception_preserves_existing_page_one_debug(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page1 = make_html_response(
        "https://shop.example.test/page-1",
        '<html><head><title>Catalog Page</title></head><body><h1>P1</h1><a class="next" href="/page-2">Next</a></body></html>',
    )
    calls = 0

    async def fake_fetch(*_args: Any, **_kwargs: Any) -> Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return page1
        raise RuntimeError("page 2 transport exploded")

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)
    monkeypatch.setattr(
        "scrapeyard.engine.pagination._pagination_url_is_safe",
        AsyncMock(return_value=True),
    )

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/page-1",
            "selectors": {"title": "h1"},
            "pagination": {"next": "a.next", "max_pages": 3},
        }
    )
    result = await scrape_target(
        target,
        adaptive=False,
        retry=RetryConfig(max_attempts=1),
        adaptive_dir=str(tmp_path),
    )
    assert result.is_failed
    assert result.debug is not None
    assert result.debug["page_title"] == "Catalog Page"
    assert result.debug["main_document_status"] == 200
    assert result.debug["final_url"] == "https://shop.example.test/page-1"
    assert result.debug["selector_counts"] == {"title": 1}


@pytest.mark.asyncio
async def test_perf1_replay_non_ascii_and_populate_fetch_debug_offload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://shop.example.test/cafe"
    html = "<html><head><title>Café Menu</title></head><body><h1>Espresso €4.50</h1></body></html>"
    cache = PageCache.for_project(PageCacheMode.record, str(tmp_path / "cache"), "demo")
    cache.store(url, "basic", html=html, final_url=url, status=200, content_type="text/html")

    offloaded: list[str] = []
    real_run_thread_work = scraper_module.run_thread_work

    async def spy_run_thread_work(fn: Any, *args: Any, **kwargs: Any) -> Any:
        offloaded.append(getattr(fn, "__name__", repr(fn)))
        return await real_run_thread_work(fn, *args, **kwargs)

    monkeypatch.setattr(scraper_module, "run_thread_work", spy_run_thread_work)

    budget = RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=10_000,
        max_extracted_records=100,
        max_serialized_result_bytes=10_000,
        max_browser_debug_bytes=10_000,
    )
    target = TargetConfig(url=url, selectors={"title": "h1"})
    with activate_page_cache(PageCache(mode=PageCacheMode.replay, root=cache.root)):
        result = await scrape_target(
            target,
            adaptive=False,
            retry=RetryConfig(max_attempts=1),
            adaptive_dir=str(tmp_path / "adaptive"),
            budget=budget,
        )

    assert result.is_success
    assert result.data[0]["title"] == "Espresso €4.50"
    assert result.debug is not None
    assert result.debug["page_title"] == "Café Menu"
    assert budget.fetched_bytes == len(html.encode("utf-8"))
    assert "populate_fetch_debug" in offloaded

    # Verify ClickSnapshot.parsed() works cleanly with empty body and non-ASCII text.
    snap = ClickSnapshot.capture(
        html,
        {
            "url": url,
            "status": 200,
            "reason": "OK",
            "cookies": {},
            "headers": {"content-type": "text/html"},
            "request_headers": {},
            "encoding": "",
        },
    )
    with snap.parsed() as parsed:
        assert parsed.css("h1::text").get() == "Espresso €4.50"


@pytest.mark.asyncio
async def test_perf7_selector_debug_computed_once_and_transform_cache_shared_across_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page1 = make_html_response(
        "https://shop.example.test/p1",
        "<html><head><title>Catalog</title></head><body>"
        "<nav>My account</nav>"
        '<div class="card">Summer sale</div>'
        '<div class="card"><h2>  First  </h2></div>'
        '<a class="next" href="/p2">Next</a>'
        "</body></html>",
    )
    page2 = make_html_response(
        "https://shop.example.test/p2",
        "<html><head><title>Catalog</title></head><body>"
        '<div class="card"><h2>  Second  </h2></div>'
        "</body></html>",
    )
    responses: Iterator[Response] = iter([page1, page2])

    async def fake_fetch(*_args: Any, **_kwargs: Any) -> Response:
        return next(responses)

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)
    monkeypatch.setattr(
        "scrapeyard.engine.pagination._pagination_url_is_safe",
        AsyncMock(return_value=True),
    )

    selector_debug_calls = 0
    real_selector_debug = scraper_module._selector_debug

    def spy_selector_debug(page: Any, target: TargetConfig) -> dict[str, Any]:
        nonlocal selector_debug_calls
        selector_debug_calls += 1
        return real_selector_debug(page, target)

    monkeypatch.setattr(scraper_module, "_selector_debug", spy_selector_debug)

    parse_pipeline_calls = 0
    real_parse_pipeline = selectors_module.parse_transform_pipeline

    def spy_parse_pipeline(raw: str) -> Any:
        nonlocal parse_pipeline_calls
        parse_pipeline_calls += 1
        return real_parse_pipeline(raw)

    monkeypatch.setattr(selectors_module, "parse_transform_pipeline", spy_parse_pipeline)

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/p1",
            "item_selector": ".card",
            "selectors": {"name": {"query": "h2::text", "transform": "trim | uppercase"}},
            "pagination": {"next": "a.next", "max_pages": 3},
        }
    )

    result = await scrape_target(
        target,
        adaptive=False,
        retry=RetryConfig(max_attempts=1),
        adaptive_dir=str(tmp_path),
    )

    assert result.is_success
    assert [row["name"] for row in result.data] == [None, "FIRST", "SECOND"]
    # Page 1 has "My account" (access-denial signal), a card without fields and then a valid
    # card, so it shows its expected content -> _selector_debug ran in
    # _fetch_page and was reused in _scrape_first_page without running a second time.
    assert selector_debug_calls == 1
    assert result.debug is not None
    assert result.debug["item_selector_count"] == 2
    assert result.debug["selector_counts"] == {"name": 1}
    assert "_selector_debug_computed" not in result.debug
    # Transform pipeline was parsed once and reused across both paginated pages.
    assert parse_pipeline_calls == 1
    assert not hasattr(scraper_module, "ScrapePageResult")


# --- Adversarial fixes A1, A2, A3, A4, A6, A7, A8 ---


def _adaptive_response(
    url: str,
    html: str,
    db_path: Path,
    *,
    keep_comments: bool = False,
) -> Response:
    return Response(
        url=url,
        text=html,
        body=b"",
        status=200,
        reason="OK",
        cookies={},
        headers={"content-type": "text/html"},
        request_headers={},
        encoding="",
        auto_match=True,
        keep_comments=keep_comments,
        storage_args={"storage_file": str(db_path), "url": "https://shop.example.test/"},
    )


@pytest.mark.asyncio
async def test_a1_adaptive_optional_field_does_not_relocate_while_broken_field_relocates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cleanup_site_packages_db()
    adaptive_dir = tmp_path / "adaptive"

    # Run 1: Card 1 has optional .sale-badge, Card 2 does NOT.
    html_v1 = (
        "<html><body>"
        '<div class="product" data-sku="A1">'
        '<h2 class="title">Widget One</h2>'
        '<span class="price">$19.99</span>'
        '<span class="sale-badge">20% OFF</span>'
        "</div>"
        '<div class="product" data-sku="A2">'
        '<h2 class="title">Widget Two</h2>'
        '<span class="price">$29.99</span>'
        '<span class="stock-note">In Stock</span>'
        "</div>"
        "</body></html>"
    )
    # Run 2: .price breaks site-wide (renamed .cost on all cards), while .sale-badge still
    # exists on Card 1 only (optional field must stay None on Card 2, never relocate!).
    html_v2 = (
        "<html><body>"
        '<div class="product" data-sku="A1">'
        '<h2 class="title">Widget One</h2>'
        '<span class="cost">$17.99</span>'
        '<span class="sale-badge">25% OFF</span>'
        "</div>"
        '<div class="product" data-sku="A2">'
        '<h2 class="title">Widget Two</h2>'
        '<span class="cost">$27.99</span>'
        '<span class="stock-note">In Stock</span>'
        "</div>"
        "</body></html>"
    )
    pages = iter([html_v1, html_v2])

    async def fake_fetch(
        _fetcher_cls: Any, url: str, call_kwargs: dict[str, Any], **_opts: Any
    ) -> Response:
        custom_config = call_kwargs.get("custom_config") or {}
        return Response(
            url=url,
            text=next(pages),
            body=b"",
            status=200,
            reason="OK",
            cookies={},
            headers={"content-type": "text/html"},
            request_headers={},
            encoding="",
            **custom_config,
        )

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/products",
            "item_selector": ".product",
            "selectors": {
                "title": ".title",
                "price": ".price",
                "sale_badge": ".sale-badge",
            },
        }
    )

    first = await scrape_target(
        target,
        adaptive=True,
        retry=RetryConfig(max_attempts=1),
        adaptive_dir=str(adaptive_dir),
    )
    assert first.is_success
    assert first.data == [
        {
            "title": "Widget One",
            "price": "$19.99",
            "sale_badge": "20% OFF",
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "unknown",
        },
        {
            "title": "Widget Two",
            "price": "$29.99",
            "sale_badge": None,
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "unknown",
        },
    ]

    budget = RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=100_000,
        max_extracted_records=100,
        max_serialized_result_bytes=100_000,
        max_browser_debug_bytes=10_000,
    )
    second = await scrape_target(
        target,
        adaptive=True,
        retry=RetryConfig(max_attempts=1),
        adaptive_dir=str(adaptive_dir),
        budget=budget,
    )
    assert second.is_success
    assert second.data == [
        {
            "title": "Widget One",
            "price": "$17.99",
            "sale_badge": "25% OFF",
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "unknown",
        },
        {
            "title": "Widget Two",
            "price": "$27.99",
            "sale_badge": None,
            "pricing_visibility": "explicit",
            "display_price_text": None,
            "stock_status": "unknown",
        },
    ]
    assert budget.estimated_result_bytes > 0

    # Focused relocation pass also enforces BudgetExceeded when relocated values blow the budget.
    tight_budget = RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=100_000,
        max_extracted_records=100,
        max_serialized_result_bytes=120,
        max_browser_debug_bytes=10_000,
    )
    huge_relocated = _adaptive_response(
        target.url,
        (
            "<html><body>"
            '<div class="product" data-sku="A1">'
            '<h2 class="title">W</h2>'
            f'<span class="cost">{"$9" * 80}</span>'
            '<span class="sale-badge">S</span>'
            "</div>"
            "</body></html>"
        ),
        adaptive_dir / "scrapling.db",
    )
    with pytest.raises(BudgetExceeded) as exc_info:
        scraper_module._extract_page_data(huge_relocated, target, budget=tight_budget)
    assert exc_info.value.limit_name is BudgetLimitName.serialized_result_bytes
    assert not _site_packages_adaptive_db().exists()


@pytest.mark.asyncio
async def test_a1_adaptive_single_page_without_item_selector_relocates_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cleanup_site_packages_db()
    adaptive_dir = tmp_path / "adaptive"

    html_v1 = (
        "<html><body><main>"
        '<h1 class="product-title" data-role="name">Deluxe Widget</h1>'
        '<span class="product-price" data-role="price">$49.99</span>'
        "</main></body></html>"
    )
    html_v2 = (
        "<html><body><main>"
        '<h1 class="headline" data-role="name">Deluxe Widget Pro</h1>'
        '<span class="amount" data-role="price">$59.99</span>'
        "</main></body></html>"
    )
    html_unrelated = "<html><body><footer><p>Copyright 2026</p></footer></body></html>"
    pages = iter([html_v1, html_v2, html_unrelated])

    async def fake_fetch(
        _fetcher_cls: Any, url: str, call_kwargs: dict[str, Any], **_opts: Any
    ) -> Response:
        custom_config = call_kwargs.get("custom_config") or {}
        return Response(
            url=url,
            text=next(pages),
            body=b"",
            status=200,
            reason="OK",
            cookies={},
            headers={"content-type": "text/html"},
            request_headers={},
            encoding="",
            **custom_config,
        )

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/detail",
            "selectors": {"title": ".product-title", "price": ".product-price"},
        }
    )

    first = await scrape_target(
        target, adaptive=True, retry=RetryConfig(max_attempts=1), adaptive_dir=str(adaptive_dir)
    )
    assert first.is_success
    assert first.data[0]["title"] == "Deluxe Widget"
    assert first.data[0]["price"] == "$49.99"

    second = await scrape_target(
        target, adaptive=True, retry=RetryConfig(max_attempts=1), adaptive_dir=str(adaptive_dir)
    )
    assert second.is_success
    assert second.data[0]["title"] == "Deluxe Widget Pro"
    assert second.data[0]["price"] == "$59.99"
    assert second.data[0]["pricing_visibility"] == "explicit"

    # Saved fingerprints remain the genuine v1 elements, not overwritten by relocated v2 elements.
    probe = _adaptive_response(target.url, "<html></html>", adaptive_dir / "scrapling.db")
    assert probe.retrieve("title")["attributes"]["class"] == "product-title"
    assert probe.retrieve("price")["attributes"]["class"] == "product-price"

    # Unrelated page does not hallucinate matches at percentage=70.
    third = await scrape_target(
        target, adaptive=True, retry=RetryConfig(max_attempts=1), adaptive_dir=str(adaptive_dir)
    )
    assert third.is_success
    assert third.data[0]["title"] is None
    assert third.data[0]["price"] is None
    assert not _site_packages_adaptive_db().exists()


@pytest.mark.asyncio
async def test_a2_adaptive_challenge_page_never_hallucinates_selector_matches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cleanup_site_packages_db()
    adaptive_dir = tmp_path / "adaptive"

    catalog_html = (
        "<html><head><title>Catalog</title></head><body>"
        '<div class="product" data-sku="A1">'
        '<h2 class="title">Widget Alpha</h2>'
        '<span class="price">$19.99</span>'
        "</div>"
        "</body></html>"
    )
    challenge_html = (
        "<html><head><title>Just a moment...</title></head><body>"
        '<div id="cf-challenge">'
        "<h1>Verify you are human</h1>"
        "<p>Checking your browser before accessing the site.</p>"
        "</div>"
        "</body></html>"
    )
    pages = iter([catalog_html, challenge_html])

    async def fake_fetch(
        _fetcher_cls: Any, url: str, call_kwargs: dict[str, Any], **_opts: Any
    ) -> Response:
        custom_config = call_kwargs.get("custom_config") or {}
        return Response(
            url=url,
            text=next(pages),
            body=b"",
            status=200,
            reason="OK",
            cookies={},
            headers={"content-type": "text/html"},
            request_headers={},
            encoding="",
            **custom_config,
        )

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/products",
            "item_selector": ".product",
            "selectors": {"title": ".title", "price": ".price"},
        }
    )

    first = await scrape_target(
        target, adaptive=True, retry=RetryConfig(max_attempts=1), adaptive_dir=str(adaptive_dir)
    )
    assert first.is_success

    second = await scrape_target(
        target, adaptive=True, retry=RetryConfig(max_attempts=1), adaptive_dir=str(adaptive_dir)
    )
    assert second.is_failed
    assert second.error_type == ErrorType.challenge_page
    assert second.data == []
    assert second.debug is not None
    assert second.debug["item_selector_count"] == 0
    assert second.debug["selector_counts"] == {"title": 0, "price": 0}

    # Direct count helper also never invokes Scrapling adaptive relocation.
    renamed = _adaptive_response(
        target.url,
        '<html><body><div class="card" data-sku="A1"><h2 class="heading">X</h2></div></body></html>',
        adaptive_dir / "scrapling.db",
    )
    assert count_selector_matches_strict(renamed, ".product") == 0
    assert count_selector_matches_strict(renamed, ".title", field_name="title") == 0
    assert not _site_packages_adaptive_db().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_page_param", [False, True])
async def test_a2_adaptive_pagination_stops_exhausted_without_relocating_next_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_page_param: bool,
) -> None:
    _cleanup_site_packages_db()
    adaptive_dir = tmp_path / "adaptive"

    page1_html = (
        "<html><body>"
        '<div class="product"><h2 class="title">Item 1</h2></div>'
        '<nav><a class="nav-link" href="/about">About</a>'
        '<a class="next-page" href="/products?page=2">Next</a></nav>'
        "</body></html>"
    )
    page2_html = (
        "<html><body>"
        '<div class="product"><h2 class="title">Item 2</h2></div>'
        '<nav><a class="nav-link" href="/contact">Contact</a>'
        '<a class="prev-page" href="/products?page=1">Prev</a></nav>'
        "</body></html>"
    )
    fetched_urls: list[str] = []

    async def fake_fetch(
        _fetcher_cls: Any, url: str, call_kwargs: dict[str, Any], **_opts: Any
    ) -> Response:
        fetched_urls.append(url)
        custom_config = call_kwargs.get("custom_config") or {}
        html = page1_html if len(fetched_urls) == 1 else page2_html
        return Response(
            url=url,
            text=html,
            body=b"",
            status=200,
            reason="OK",
            cookies={},
            headers={"content-type": "text/html"},
            request_headers={},
            encoding="",
            **custom_config,
        )

    monkeypatch.setattr(
        "scrapeyard.engine.scraper.resolve_public_url",
        lambda url: ResolvedPublicURL(url, "shop.example.test", "shop.example.test"),
    )
    monkeypatch.setattr("scrapeyard.engine.scraper.fetch_basic_response", fake_fetch)
    monkeypatch.setattr(
        "scrapeyard.engine.pagination._pagination_url_is_safe",
        AsyncMock(return_value=True),
    )

    pagination_cfg: dict[str, Any] = {"next": "a.next-page", "max_pages": 5}
    if use_page_param:
        pagination_cfg["page_param"] = "page"

    target = TargetConfig.model_validate(
        {
            "url": "https://shop.example.test/products",
            "item_selector": ".product",
            "selectors": {"title": ".title"},
            "pagination": pagination_cfg,
        }
    )

    result = await scrape_target(
        target, adaptive=True, retry=RetryConfig(max_attempts=1), adaptive_dir=str(adaptive_dir)
    )
    assert result.is_success
    assert result.pages_scraped == 2
    assert result.pagination_stop_reason == "exhausted"
    assert [row["title"] for row in result.data] == ["Item 1", "Item 2"]
    assert len(fetched_urls) == 2

    # Pagination never saves a fingerprint for a.next-page either.
    probe = _adaptive_response(target.url, "<html></html>", adaptive_dir / "scrapling.db")
    assert probe.retrieve("a.next-page") is None
    assert not _site_packages_adaptive_db().exists()


def test_a3_adaptive_comma_separated_css_selector_never_collides_or_duplicates(
    tmp_path: Path,
) -> None:
    _cleanup_site_packages_db()
    db_path = tmp_path / "scrapling.db"
    url = "https://shop.example.test/item"

    p1 = _adaptive_response(
        url,
        '<html><body><div class="box"><span class="sale-price" data-p="1">$15.00</span></div></body></html>',
        db_path,
    )
    assert extract_selectors_strict(p1, {"price": ".sale-price, .regular-price"}) == {
        "price": "$15.00"
    }
    # Branches saved under their own canonical selectors, never colliding on shared "price".
    assert p1.retrieve("price") is None
    assert p1.retrieve(".sale-price") is not None

    # Second branch matches directly without relocating the first branch to duplicate the result.
    p2 = _adaptive_response(
        url,
        '<html><body><div class="box"><span class="regular-price" data-p="2">$20.00</span></div></body></html>',
        db_path,
    )
    assert extract_selectors_strict(p2, {"price": ".sale-price, .regular-price"}) == {
        "price": "$20.00"
    }

    # Both branches present -> exact two values, no duplicates.
    p3 = _adaptive_response(
        url,
        (
            '<html><body><div class="box">'
            '<span class="sale-price" data-kind="sale">$12.00</span>'
            '<span class="regular-price" data-kind="reg">$20.00</span>'
            "</div></body></html>"
        ),
        db_path,
    )
    assert extract_selectors_strict(p3, {"price": ".sale-price, .regular-price"}) == {
        "price": ["$12.00", "$20.00"]
    }

    # When both branches miss on renamed classes, each branch relocates independently without collision.
    p4 = _adaptive_response(
        url,
        (
            '<html><body><div class="box">'
            '<span class="promo-cost" data-kind="sale">$11.00</span>'
            '<span class="list-cost" data-kind="reg">$21.00</span>'
            "</div></body></html>"
        ),
        db_path,
    )
    assert extract_selectors_strict(p4, {"price": ".sale-price, .regular-price"}) == {
        "price": ["$11.00", "$21.00"]
    }
    assert not _site_packages_adaptive_db().exists()


def test_a4_adaptive_comment_and_pi_only_scopes_do_not_crash(tmp_path: Path) -> None:
    _cleanup_site_packages_db()
    db_path = tmp_path / "scrapling.db"
    url = "https://shop.example.test/comments"

    seed = _adaptive_response(
        url,
        '<html><body><div class="card"><h2 class="title">Seed</h2></div></body></html>',
        db_path,
        keep_comments=True,
    )
    seed_card = select_items_strict(seed, ".card")[0]
    assert extract_selectors_strict(seed_card, {"title": ".title"}) == {"title": "Seed"}

    for html in (
        '<html><body><div class="card"><!-- comment only --></div></body></html>',
        '<html><body><div class="card"><?xml-stylesheet type="text/css"?></div></body></html>',
    ):
        page = _adaptive_response(url, html, db_path, keep_comments=True)
        card = select_items_strict(page, ".card")[0]
        assert extract_selectors_strict(card, {"title": ".title"}) == {"title": None}
    assert not _site_packages_adaptive_db().exists()


@pytest.mark.asyncio
async def test_a6_populate_fetch_debug_offloads_when_page_title_is_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offloaded: list[str] = []
    real_run_thread_work = scraper_module.run_thread_work

    async def spy_run_thread_work(fn: Any, *args: Any, **kwargs: Any) -> Any:
        offloaded.append(getattr(fn, "__name__", repr(fn)))
        return await real_run_thread_work(fn, *args, **kwargs)

    monkeypatch.setattr(scraper_module, "run_thread_work", spy_run_thread_work)
    response = make_html_response(
        "https://shop.example.test/p",
        "<html><head><title>Recovered Title</title></head><body>Hello</body></html>",
    )

    # Empty string page_title is falsy in populate_fetch_debug and triggers full HTML serialization,
    # so _populate_fetch_debug MUST offload it to run_thread_work.
    debug_empty_title: dict[str, Any] = {
        "page_title": "",
        "_html_excerpt_captured": True,
        "html_excerpt": "Hello",
    }
    await scraper_module._populate_fetch_debug(
        debug_empty_title, response, "https://shop.example.test/p", budget=None
    )
    assert offloaded == ["populate_fetch_debug"]
    assert debug_empty_title["page_title"] == "Recovered Title"

    # Non-empty page_title + captured excerpt stays inline without threadpool overhead.
    offloaded.clear()
    debug_ready: dict[str, Any] = {
        "page_title": "Already Set",
        "_html_excerpt_captured": True,
        "html_excerpt": "Hello",
    }
    await scraper_module._populate_fetch_debug(
        debug_ready, response, "https://shop.example.test/p", budget=None
    )
    assert offloaded == []
    assert debug_ready["page_title"] == "Already Set"


def test_a7_select_fast_lxml_empty_string_xpath_scalar_parity() -> None:
    page = make_html_response(
        "https://example.com",
        "<html><body><h1>Hello</h1></body></html>",
    )
    assert extract_selectors_strict(
        page,
        {
            "missing_str": SelectorLong(query="string(//missing)", type="xpath"),
            "missing_norm": SelectorLong(query="normalize-space(//missing)", type="xpath"),
        },
    ) == {"missing_str": None, "missing_norm": None}
    assert (
        count_selector_matches_strict(
            page, SelectorLong(query="string(//missing)", type="xpath")
        )
        == 0
    )

    with pytest.raises(SelectorExecutionError) as exc_info:
        extract_selectors_strict(
            page,
            {"cnt": SelectorLong(query="count(//h1)", type="xpath")},
        )
    assert exc_info.value.debug["exception_type"] == "TypeError"


def test_a8_detection_unicode_span_overlap_long_s_and_price_value_whitespace() -> None:
    # 1. Span starting inside expanded 'İ' ('i\u0307') includes 'İ' via overlap detection.
    vis_overlap, display_overlap = detect_pricing_visibility(
        {"price": None},
        SimpleNamespace(text="İfoo"),
        MapDetectionConfig(text_patterns=["\u0307foo"]),
    )
    assert vis_overlap == "map"
    assert display_overlap == "İfoo"

    # 2. U+017F ('ſ') must not be falsely matched via re.IGNORECASE instead of real 'See Price'.
    vis_long_s, display_long_s = detect_pricing_visibility(
        {"price": None},
        SimpleNamespace(text="İ ſee price — See Price"),
        MapDetectionConfig(text_patterns=["see price"]),
    )
    assert vis_long_s == "map"
    assert display_long_s == "See Price"

    # 3. Empty text pattern with length-expanding Unicode still yields cart_only / None.
    vis_empty, display_empty = detect_pricing_visibility(
        {"price": None},
        SimpleNamespace(text="İfoo"),
        MapDetectionConfig.model_construct(
            text_patterns=[""], css_selectors=[], price_value_patterns=[]
        ),
    )
    assert vis_empty == "cart_only"
    assert display_empty is None

    # 4. _match_map_price_value normalizes non-empty pattern whitespace to match _clean_element_text.
    cfg_ws = MapDetectionConfig(price_value_patterns=["  see\n\tin  cart "])
    assert detect_pricing_visibility({"price": "see in cart"}, SimpleNamespace(text=""), cfg_ws) == (
        "cart_only",
        None,
    )
    assert (
        detect_pricing_visibility({"price": "see\n  in\tcart"}, SimpleNamespace(text=""), cfg_ws)
        == ("cart_only", None)
    )
    cfg_empty = MapDetectionConfig(price_value_patterns=[""])
    assert detect_pricing_visibility({"price": ""}, SimpleNamespace(text=""), cfg_empty) == (
        "cart_only",
        None,
    )
    assert detect_pricing_visibility({"price": None}, SimpleNamespace(text=""), cfg_empty) == (
        "cart_only",
        None,
    )
