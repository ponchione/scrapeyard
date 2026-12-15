from __future__ import annotations

import asyncio
import json
import socket
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.config.schema import FetcherType, RetryConfig, ScrapeConfig, TargetConfig
from scrapeyard.engine.pagination import paginate_target, pagination_url_key, resolve_href
from scrapeyard.engine.scraper import FetchOutcome, TargetResult
from scrapeyard.engine.url_guard import URLResolutionError
from tests.unit.worker_helpers import run_scrape_task


class _Element:
    def __init__(
        self,
        href: str | None = None,
        attributes: dict[str, str] | None = None,
    ) -> None:
        self.attrib = {}
        self.attributes = attributes or {}
        if href is not None:
            self.attrib["href"] = href


class _Page:
    def __init__(
        self,
        next_links: list[_Element] | None = None,
        xpath_links: list[_Element] | None = None,
    ) -> None:
        self._next_links = next_links or []
        self._xpath_links = xpath_links or []

    def css(self, selector: str):
        assert selector == "a.next"
        return self._next_links

    def xpath(self, selector: str):
        assert selector == "//a[contains(., 'Next')]"
        return self._xpath_links


@pytest.mark.parametrize(
    ("href", "attributes", "base_url", "expected"),
    [
        ("https://example.com/page2", None, "https://example.com/page1", "https://example.com/page2"),
        ("next", None, "https://example.com/path/page1", "https://example.com/path/next"),
        (None, {"href": "http://example.org/other"}, "http://example.org/", "http://example.org/other"),
        (None, None, "http://example.com/", None),
        ("/search", None, "https://example.com/products/page", "https://example.com/search"),
    ],
)
def test_resolve_href(
    href: str | None,
    attributes: dict[str, str] | None,
    base_url: str,
    expected: str | None,
) -> None:
    assert resolve_href(_Element(href=href, attributes=attributes), base_url) == expected


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://EXAMPLE.com./products", "https://example.com:443/products#top"),
        ("http://example.com:80/a", "http://example.com/a"),
        (
            "https://bücher.example/products?page=1",
            "https://xn--bcher-kva.example/products?page=1#next",
        ),
        ("https://[2001:0db8::1]/products", "https://[2001:db8::1]:443/products"),
    ],
)
def test_pagination_url_key_uses_canonical_url_identity(first: str, second: str):
    assert pagination_url_key(first) == pagination_url_key(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://example.com/products", "https://example.com:8443/products"),
        ("https://example.com/products?page=1", "https://example.com/products?page=2"),
    ],
)
def test_pagination_url_key_distinguishes_port_and_query(first: str, second: str):
    assert pagination_url_key(first) != pagination_url_key(second)


async def _run_paginate(
    *,
    page: _Page,
    url: str = "https://example.com/page-1",
    pagination_cfg: dict[str, Any] | None = None,
    with_pagination: bool = True,
    fetch_page: Any = None,
    extract_page_data: Any = None,
    initial_data: list[dict[str, Any]] | None = None,
    proxy_url: str | None = None,
    artifacts_dir: str | None = None,
    budget: RunBudget | None = None,
) -> tuple[TargetResult, Any, Any]:
    target_payload: dict[str, Any] = {
        "url": url,
        "fetcher": FetcherType.basic,
        "selectors": {"title": "h1"},
    }
    if with_pagination:
        target_payload["pagination"] = (
            {"next": "a.next", "max_pages": 3}
            if pagination_cfg is None
            else pagination_cfg
        )
    target = TargetConfig.model_validate(target_payload)
    result = TargetResult(
        url=target.url,
        status="success",
        data=[{"title": "first"}] if initial_data is None else list(initial_data),
        pages_scraped=1,
        debug={"final_url": target.url},
    )
    fetch_mock = AsyncMock() if fetch_page is None else fetch_page
    extract_mock = MagicMock(return_value=[{"title": "second"}]) if extract_page_data is None else extract_page_data
    kwargs: dict[str, Any] = {}
    if budget is not None:
        kwargs["budget"] = budget
    await paginate_target(
        page=page,
        target=target,
        result=result,
        fetch_target_page=fetch_mock,
        extract_page_data=extract_mock,
        retry_handler=MagicMock(spec=RetryConfig),
        fetcher_cls=object(),
        adaptive=False,
        retryable_status={500},
        adaptive_dir="/tmp/adaptive",
        proxy_url=proxy_url,
        artifacts_dir=artifacts_dir,
        **kwargs,
    )
    return result, fetch_mock, extract_mock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pagination_cfg", "page"),
    [
        ({"next": "a.next", "max_pages": 3}, _Page([_Element("/page-2")])),
        (
            {"next": {"query": "//a[contains(., 'Next')]", "type": "xpath"}, "max_pages": 2},
            _Page(xpath_links=[_Element("/page-2")]),
        ),
    ],
    ids=["css", "xpath"],
)
async def test_paginate_target_fetches_follow_on_pages_and_updates_result(pagination_cfg, page):
    fetch_page = AsyncMock(
        return_value=FetchOutcome(page=_Page([]), debug={"final_url": "https://example.com/page-2"})
    )
    result, fetch_mock, _extract = await _run_paginate(
        page=page,
        pagination_cfg=pagination_cfg,
        fetch_page=fetch_page,
        proxy_url="http://proxy:8080",
        artifacts_dir="/tmp/artifacts",
    )

    assert result.pages_scraped == 2
    assert result.pagination_stop_reason == "exhausted"
    assert result.data == [{"title": "first"}, {"title": "second"}]
    fetch_mock.assert_awaited_once()
    assert fetch_mock.await_args.args[2] == "https://example.com/page-2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "with_pagination", "pagination_cfg", "page", "fetch_return", "expected_reason", "expect_fetch"),
    [
        (
            "https://example.com/products?page=1",
            True,
            {"next": "a.next", "max_pages": 3},
            _Page([_Element("#top")]),
            None,
            "repeated_url",
            False,
        ),
        (
            "https://example.com/products?page=1",
            True,
            {"next": "a.next", "max_pages": 3},
            _Page([_Element("http://169.254.169.254/latest/meta-data")]),
            None,
            "unsafe_next_url",
            False,
        ),
        (
            "https://example.com/page-1",
            True,
            {"next": "a.next", "max_pages": 3},
            _Page([_Element("/page-2")]),
            FetchOutcome(page=_Page([]), debug={"final_url": "https://example.com/page-1"}),
            "repeated_url",
            True,
        ),
        (
            "https://example.com/page-1",
            False,
            None,
            _Page([_Element("/page-2")]),
            None,
            "not_configured",
            False,
        ),
        (
            "https://example.com/page-1",
            True,
            {"next": "a.next", "max_pages": 1},
            _Page([_Element("/page-2")]),
            None,
            "max_pages",
            False,
        ),
        (
            "https://example.com/products",
            True,
            {"next": "a.next", "max_pages": 2},
            _Page([_Element()]),
            None,
            "invalid_next_link",
            False,
        ),
    ],
    ids=[
        "fragment-self-link",
        "unsafe-next-url",
        "redirect-to-seen-url",
        "not-configured",
        "max-pages-one",
        "missing-href",
    ],
)
async def test_paginate_target_stop_reasons(
    url,
    with_pagination,
    pagination_cfg,
    page,
    fetch_return,
    expected_reason,
    expect_fetch,
):
    fetch_page = AsyncMock(return_value=fetch_return)
    result, fetch_mock, extract_mock = await _run_paginate(
        page=page,
        url=url,
        with_pagination=with_pagination,
        pagination_cfg=pagination_cfg,
        fetch_page=fetch_page,
    )

    if expect_fetch:
        fetch_mock.assert_awaited_once()
    else:
        fetch_mock.assert_not_awaited()
    extract_mock.assert_not_called()
    assert result.pagination_stop_reason == expected_reason
    assert result.pages_scraped == 1
    assert result.data == [{"title": "first"}]


@pytest.mark.parametrize("scenario", ["capped", "exhausted"])
async def test_pagination_result_matches_shared_consumer_contract(scenario, monkeypatch):
    from scrapeyard.engine import scraper

    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/pagination-coverage.json").read_text()
    )[scenario]
    config = ScrapeConfig.model_validate({
        "project": "eyebox", "name": "coverage-optics",
        "output": {"group_by": "merge"},
        "target": {
            "url": fixture["targets"][0]["url"],
            "selectors": {"name": "h1"},
            "pagination": {"next": "a.next", "max_pages": 1},
        },
    })
    page = _Page([_Element("?page=2")] if scenario == "capped" else [])
    fetch_page = AsyncMock(return_value=FetchOutcome(page=page, debug={}))
    monkeypatch.setattr(scraper, "_fetch_target_page", fetch_page)
    monkeypatch.setattr(scraper, "_selector_debug", lambda *_: {})
    monkeypatch.setattr(
        scraper, "_extract_page_data",
        lambda *args, **kwargs: [
            {key: value for key, value in fixture["results"][0].items() if key != "_source"}
        ],
    )
    result = await scraper.scrape_target(config.target, False, config.retry)
    outcome = await run_scrape_task(config, [result], job_id="contract-run")
    artifact = outcome.saved_artifact

    assert {key: artifact[key] for key in fixture} == fixture
    fetch_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_paginate_target_enforces_aggregate_record_budget_across_pages():
    budget = RunBudget(
        max_duration_seconds=60,
        max_fetched_bytes=1000,
        max_extracted_records=3,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=1000,
    )
    budget.reserve_extracted_records(2)
    fetch_page = AsyncMock(
        return_value=FetchOutcome(
            page=_Page([]),
            debug={"final_url": "https://example.com/page-2"},
        )
    )

    def reserve_page_before_extraction(_page, _target):
        budget.reserve_extracted_records(2)
        raise AssertionError("over-limit page must not be materialized")

    with pytest.raises(BudgetExceeded) as exc_info:
        await _run_paginate(
            page=_Page([_Element("/page-2")]),
            pagination_cfg={"next": "a.next", "max_pages": 2},
            initial_data=[{"title": "first"}, {"title": "second"}],
            fetch_page=fetch_page,
            extract_page_data=reserve_page_before_extraction,
            budget=budget,
        )

    assert exc_info.value.limit_name is BudgetLimitName.extracted_records
    assert exc_info.value.observed_amount == 4
    assert fetch_page.await_args.args[-1] is budget


@pytest.mark.asyncio
async def test_paginated_fetch_uses_one_overall_deadline():
    budget = RunBudget(
        max_duration_seconds=0.01,
        max_fetched_bytes=1000,
        max_extracted_records=10,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=1000,
    )

    async def blocked_fetch(*args):
        passed_budget = args[-1]
        await passed_budget.wait_for(asyncio.Event().wait())

    with pytest.raises(BudgetExceeded) as exc_info:
        await _run_paginate(
            page=_Page([_Element("/page-2")]),
            pagination_cfg={"next": "a.next", "max_pages": 2},
            fetch_page=blocked_fetch,
            budget=budget,
        )

    assert exc_info.value.limit_name is BudgetLimitName.run_duration_seconds


@pytest.mark.asyncio
async def test_blocking_pagination_dns_does_not_block_event_loop(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def blocking_resolver(*_args, **_kwargs):
        started.set()
        release.wait(timeout=1)
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 0),
            )
        ]

    monkeypatch.setattr(
        "scrapeyard.engine.url_guard.socket.getaddrinfo",
        blocking_resolver,
    )
    fetch_page = AsyncMock(
        return_value=FetchOutcome(
            page=_Page([]),
            debug={"final_url": "https://example.com/page-2"},
        )
    )
    task = asyncio.create_task(
        _run_paginate(
            page=_Page([_Element("/page-2")]),
            pagination_cfg={"next": "a.next", "max_pages": 2},
            fetch_page=fetch_page,
            extract_page_data=MagicMock(return_value=[]),
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 0.2)
        event_loop_progress = asyncio.Event()
        asyncio.get_running_loop().call_soon(event_loop_progress.set)
        await asyncio.wait_for(event_loop_progress.wait(), timeout=0.1)
    finally:
        release.set()
    await asyncio.wait_for(task, timeout=1)
    fetch_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_pagination_resolver_error_defers_to_retryable_fetch(monkeypatch):
    def failed_resolver(*_args, **_kwargs):
        raise socket.gaierror("resolver unavailable")

    monkeypatch.setattr(
        "scrapeyard.engine.url_guard.socket.getaddrinfo",
        failed_resolver,
    )
    fetch_page = AsyncMock(side_effect=URLResolutionError("resolver unavailable"))

    with pytest.raises(URLResolutionError, match="resolver unavailable"):
        await _run_paginate(
            page=_Page([_Element("https://unresolved.example.test/page-2")]),
            pagination_cfg={"next": "a.next", "max_pages": 2},
            fetch_page=fetch_page,
        )

    fetch_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_pagination_dns_lookup_obeys_run_deadline(monkeypatch):
    release = threading.Event()

    def blocking_resolver(*_args, **_kwargs):
        release.wait(timeout=1)
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 0),
            )
        ]

    monkeypatch.setattr(
        "scrapeyard.engine.url_guard.socket.getaddrinfo",
        blocking_resolver,
    )
    budget = RunBudget(
        max_duration_seconds=0.01,
        max_fetched_bytes=1000,
        max_extracted_records=10,
        max_serialized_result_bytes=4096,
        max_browser_debug_bytes=1000,
    )
    try:
        with pytest.raises(BudgetExceeded) as exc_info:
            await asyncio.wait_for(
                _run_paginate(
                    page=_Page([_Element("/page-2")]),
                    pagination_cfg={"next": "a.next", "max_pages": 2},
                    budget=budget,
                ),
                timeout=0.2,
            )
    finally:
        release.set()

    assert exc_info.value.limit_name is BudgetLimitName.run_duration_seconds


@pytest.mark.asyncio
async def test_pagination_dns_lookup_is_cancellable(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def blocking_resolver(*_args, **_kwargs):
        started.set()
        release.wait(timeout=1)
        return []

    monkeypatch.setattr(
        "scrapeyard.engine.url_guard.socket.getaddrinfo",
        blocking_resolver,
    )
    task = asyncio.create_task(
        _run_paginate(
            page=_Page([_Element("/page-2")]),
            pagination_cfg={"next": "a.next", "max_pages": 2},
        )
    )
    assert await asyncio.to_thread(started.wait, 0.2)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
