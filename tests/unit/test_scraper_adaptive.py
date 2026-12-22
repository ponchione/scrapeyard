"""Test that Scrapling adaptive DB path and browser fetch kwargs are configured correctly."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scrapeyard.config.schema import FetcherType, RetryConfig, TargetConfig
from scrapeyard.engine.browser_session import BrowserSession
from scrapeyard.engine.scraper import scrape_target


async def _capture_fetch_kwargs(
    adaptive_dir: Path,
    *,
    url: str = "http://example.com",
    fetcher: FetcherType = FetcherType.basic,
    adaptive: bool = False,
    adaptive_domain: str | None = None,
    browser: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mock_response = MagicMock(status=200)
    mock_response.css.return_value = []
    target_kwargs: dict[str, Any] = {
        "url": url,
        "fetcher": fetcher,
        "selectors": {"title": "h1"},
    }
    if adaptive_domain is not None:
        target_kwargs["adaptive_domain"] = adaptive_domain
    if browser is not None:
        target_kwargs["browser"] = browser
    target = TargetConfig(**target_kwargs)

    if fetcher is FetcherType.basic:
        with patch(
            "scrapeyard.engine.scraper.fetch_basic_response",
            AsyncMock(return_value=mock_response),
        ) as fetch:
            await scrape_target(
                target, adaptive=adaptive, retry=RetryConfig(), adaptive_dir=str(adaptive_dir)
            )
            return fetch.await_args.args[2]

    with patch.object(BrowserSession, "fetch", AsyncMock(return_value=mock_response)) as fetch:
        await scrape_target(
            target, adaptive=adaptive, retry=RetryConfig(), adaptive_dir=str(adaptive_dir)
        )
        return fetch.await_args.args[1]


@pytest.mark.asyncio
async def test_adaptive_db_path_creates_missing_dir_and_passes_storage_args(tmp_path):
    adaptive_dir = tmp_path / "missing" / "adaptive"
    assert not adaptive_dir.exists()

    kwargs = await _capture_fetch_kwargs(adaptive_dir, adaptive=True)

    custom_config = kwargs["custom_config"]
    assert custom_config["auto_match"] is True
    assert custom_config["storage_args"]["storage_file"] == str(adaptive_dir / "scrapling.db")
    assert custom_config["storage_args"]["url"] == "http://example.com/"
    assert adaptive_dir.exists()


@pytest.mark.asyncio
async def test_adaptive_false_passes_no_adaptive_kwargs(tmp_path):
    kwargs = await _capture_fetch_kwargs(tmp_path / "adaptive", adaptive=False)
    assert kwargs["custom_config"] == {}


@pytest.mark.asyncio
async def test_dynamic_fetcher_adaptive_uses_custom_config_and_domain_override(tmp_path):
    adaptive_dir = tmp_path / "adaptive"
    kwargs = await _capture_fetch_kwargs(
        adaptive_dir,
        url="https://www.example.com/products",
        fetcher=FetcherType.dynamic,
        adaptive=True,
        adaptive_domain="example.com",
    )

    assert "auto_save" not in kwargs
    assert "adaptor" not in kwargs
    assert kwargs["custom_config"]["auto_match"] is True
    assert kwargs["custom_config"]["storage_args"]["storage_file"] == str(
        adaptive_dir / "scrapling.db"
    )
    assert kwargs["custom_config"]["storage_args"]["url"] == "https://example.com/"


@pytest.mark.asyncio
@pytest.mark.parametrize("fetcher", [FetcherType.dynamic, FetcherType.stealthy])
async def test_browser_fetchers_use_browser_friendly_defaults(tmp_path, fetcher):
    kwargs = await _capture_fetch_kwargs(tmp_path / "adaptive", fetcher=fetcher)

    assert kwargs["timeout"] == 60000
    assert kwargs["disable_resources"] is True
    assert kwargs["network_idle"] is False
    if fetcher is FetcherType.stealthy:
        for unsupported in ("stealth", "hide_canvas", "useragent"):
            assert unsupported not in kwargs


@pytest.mark.asyncio
async def test_browser_override_changes_fetcher_kwargs(tmp_path):
    kwargs = await _capture_fetch_kwargs(
        tmp_path / "adaptive",
        fetcher=FetcherType.dynamic,
        browser={
            "timeout_ms": 90000,
            "disable_resources": False,
            "network_idle": True,
            "wait_for_selector": ".product-card a",
            "wait_ms": 1250,
        },
    )

    assert kwargs["timeout"] == 90000
    assert kwargs["disable_resources"] is False
    assert kwargs["network_idle"] is True
    assert kwargs["wait_selector"] == ".product-card a"
    assert kwargs["wait"] == 1250


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("click_side_effect", "click_wait_ms", "expect_wait"),
    [(None, 750, True), (TimeoutError(), None, False)],
    ids=["clicks-and-waits", "fails-open-when-absent"],
)
async def test_browser_click_selector_runs_in_page_action(
    tmp_path, click_side_effect, click_wait_ms, expect_wait
):
    browser_cfg: dict[str, Any] = {
        "click_selector": "button.accept-age-gate",
        "click_timeout_ms": 3000,
        "wait_for_selector": ".product-card a",
    }
    if click_wait_ms is not None:
        browser_cfg["click_wait_ms"] = click_wait_ms

    kwargs = await _capture_fetch_kwargs(
        tmp_path / "adaptive",
        fetcher=FetcherType.dynamic,
        browser=browser_cfg,
    )
    assert kwargs["wait_selector"] == ".product-card a"

    page = MagicMock(url="http://example.com")
    page.title = AsyncMock(return_value="Example")
    page.evaluate = AsyncMock(return_value="<html><body>Products</body></html>")
    page.locator.return_value.click = AsyncMock(side_effect=click_side_effect)
    page.wait_for_timeout = AsyncMock(return_value=None)

    result = await kwargs["page_action"](page)

    assert result is page
    page.locator.assert_called_once_with("button.accept-age-gate")
    page.locator.return_value.click.assert_awaited_once_with(timeout=3000)
    if expect_wait:
        page.wait_for_timeout.assert_awaited_once_with(click_wait_ms)
    else:
        page.wait_for_timeout.assert_not_awaited()
