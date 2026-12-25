"""Real-browser fixture runs: traffic report, browser reuse, subrequest blocking, a crash.

A local HTTP server answers for every ``*.test`` host; Chromium resolves those
names to it, so first- and third-party requests are observable without network
access. Skipped when Playwright's Chromium build is not installed.
"""

from __future__ import annotations

import asyncio
import json
import os
import resource
import signal
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import playwright
import pytest
from scrapling import PlayWrightFetcher
from scrapling.engines.pw import PlaywrightEngine

from scrapeyard.common.budgets import RunBudget
from scrapeyard.config.schema import RetryConfig, TargetConfig
from scrapeyard.engine import browser_debug, browser_session
from scrapeyard.engine.browser_pool import BrowserPool, activate_browser_pool
from scrapeyard.engine.scraper import TargetStatus, scrape_target


def _chromium_installed() -> bool:
    try:
        manifest = Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
        browsers = json.loads(manifest.read_text())["browsers"]
        revision = next(b["revision"] for b in browsers if b["name"] == "chromium")
    except (OSError, KeyError, StopIteration, ValueError):
        return False
    root = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    # Scrapling launches channel "chromium", the full build, never the headless shell.
    return (root / f"chromium-{revision}").is_dir()


pytestmark = pytest.mark.skipif(not _chromium_installed(), reason="Playwright Chromium not installed")

PRODUCTS = 20
_CARDS = "".join(
    f'<li class="product"><span class="name">Item {n}</span><span class="price">${n}.99</span></li>'
    for n in range(1, PRODUCTS + 1)
)
# Synchronous XHR keeps each beacon inside page load, so request counts are exact.
_BEACON = (
    "try {{ const x = new XMLHttpRequest(); x.open('GET', '{url}', false); x.send(); }}"
    " catch (e) {{}}"
)
PAGES: dict[tuple[str, str], tuple[str, str]] = {
    ("www.example.test", "/catalog"): ("text/html", (
        "<!doctype html><html><head><title>Catalog</title>"
        '<link rel="stylesheet" href="/style.css">'
        '<script src="/app.js"></script>'
        '<script src="http://tags.example-ads.test/tag.js"></script>'
        f'</head><body><ul id="grid">{_CARDS}</ul>'
        '<iframe src="http://widgets.example-ads.test/frame.html"></iframe>'
        "</body></html>"
    )),
    ("www.example.test", "/style.css"): ("text/css", "li { color: black; }"),
    ("www.example.test", "/app.js"): ("text/javascript", _BEACON.format(url="/api/beacon?e=view")),
    ("www.example.test", "/api/beacon"): ("application/json", "{}"),
    ("tags.example-ads.test", "/tag.js"): (
        "text/javascript", _BEACON.format(url="http://collect.example-metrics.test/b?e=1"),
    ),
    ("collect.example-metrics.test", "/b"): ("application/json", "{}"),
    ("widgets.example-ads.test", "/frame.html"): ("text/html", "<html><body>ad</body></html>"),
    # Cards rendered by a script from a third-party CDN.
    ("www.example.test", "/cdn-catalog"): ("text/html", (
        "<!doctype html><html><head><title>Catalog</title>"
        '<script src="http://tags.example-ads.test/tag.js"></script>'
        '</head><body><ul id="grid"></ul>'
        '<script src="http://static.example-cdn.test/grid.js"></script>'
        "</body></html>"
    )),
    ("static.example-cdn.test", "/grid.js"): (
        "text/javascript", f"document.getElementById('grid').innerHTML = {json.dumps(_CARDS)};",
    ),
}
# An embedded frame's own failure says nothing about the page around it.
NOT_FOUND = {("widgets.example-ads.test", "/frame.html")}
# The first "next" link is hidden, and each click empties the grid before filling it.
PAGES["www.example.test", "/click-catalog"] = ("text/html", """<!doctype html><title>Catalog</title>
<ul id="grid"></ul><a class="next" style="display:none" href="#">Next</a>
<a class="next" id="next" href="#">Next</a>
<script>
let page = 0;
const grid = document.getElementById('grid'), next = document.getElementById('next');
const fill = () => { grid.innerHTML = `<li class="product"><span class="name">Item ${++page}</span></li>`; };
fill();
next.onclick = event => {
    event.preventDefault();
    grid.innerHTML = '';
    if (page === 2) next.remove();
    setTimeout(fill, 300);
};
</script>""")
# A synchronous request stops the page until it is answered. ?stop= says when the page makes it.
PAGES["www.example.test", "/stuck-catalog"] = ("text/html", f"""<!doctype html><title>Catalog</title>
<ul id="grid"></ul><a class="next" id="next" href="#">Next</a><p hidden>{"x" * 100_000}</p>
<script>
let page = 0;
const stop = new URLSearchParams(location.search).get('stop');
const grid = document.getElementById('grid'), next = document.getElementById('next');
const stopIf = moment => {{ if (stop === moment) {{ {_BEACON.format(url="/unanswered-once")} }} }};
const fill = () => {{
    if (page === 1) stopIf('before-items');
    grid.innerHTML = `<li class="product"><span class="name">Item ${{++page}}</span></li>`;
    if (page === 2) setTimeout(stopIf, 50, 'after-items');
    if (page === 3) next.remove();
}};
fill();
document.addEventListener('DOMContentLoaded', () => setTimeout(stopIf, 0, 'load'));
next.onclick = event => {{ event.preventDefault(); setTimeout(fill, 20); }};
</script>""")
THIRD_PARTY = ("tags.example-ads.test", "collect.example-metrics.test", "widgets.example-ads.test")


class FixtureSite:
    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.unanswered = 0
        self._closing = threading.Event()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return None

            def do_GET(self) -> None:
                host = (self.headers.get("Host") or "").split(":")[0]
                path = self.path.split("?")[0]
                site.hits[host] += 1
                if path == "/unanswered-once" and not site.unanswered:
                    site.unanswered += 1
                    site._closing.wait(60)
                    return
                content_type, body = PAGES.get((host, path), ("text/plain", ""))
                payload = body.encode()
                found = (host, path) in PAGES and (host, path) not in NOT_FOUND
                self.send_response(200 if found else 404)
                self.send_header("Content-Type", content_type)
                if path.endswith(".js"):
                    self.send_header("Cache-Control", "public, max-age=600")
                # One length-less (close-delimited) body exercises measured sizes.
                if (host, path) != ("collect.example-metrics.test", "/b"):
                    self.send_header("Content-Length", str(len(payload)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        ).start()

    def close(self) -> None:
        self._closing.set()
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture()
def fixture_site(monkeypatch: pytest.MonkeyPatch) -> Iterator[FixtureSite]:
    site = FixtureSite()
    launch_kwargs = PlaywrightEngine._PlaywrightEngine__launch_kwargs  # type: ignore[attr-defined]

    def mapped_launch_kwargs(engine: Any) -> dict[str, Any]:
        kwargs = launch_kwargs(engine)
        rule = f"--host-resolver-rules=MAP *.test 127.0.0.1:{site.port}"
        return {**kwargs, "args": [*kwargs.get("args", []), rule]}

    monkeypatch.setattr(PlaywrightEngine, "_PlaywrightEngine__launch_kwargs", mapped_launch_kwargs)
    try:
        yield site
    finally:
        site.close()


async def scrape_fixture(
    tmp_path: Path, path: str = "/catalog", pagination: dict[str, Any] | None = None,
    attempts: int = 1, **browser: Any,
) -> tuple[Any, dict[str, Any], RunBudget]:
    target = TargetConfig.model_validate({
        "url": f"http://www.example.test{path}",
        "fetcher": "dynamic",
        "browser": {"timeout_ms": 20_000, **browser},
        "item_selector": "li.product",
        "selectors": {"name": ".name::text", "price": ".price::text"},
        "pagination": pagination,
    })
    budget = RunBudget(
        max_duration_seconds=45,
        max_fetched_bytes=10_000_000,
        max_extracted_records=1000,
        max_serialized_result_bytes=1_000_000,
        max_browser_debug_bytes=1_000_000,
    )
    result = await scrape_target(
        target, adaptive=False, retry=RetryConfig(max_attempts=attempts),
        adaptive_dir=str(tmp_path), budget=budget,
    )
    assert result.status is TargetStatus.success, result.errors
    return result, budget.snapshot()["traffic"], budget


async def test_report_lists_hosts_and_reuse_and_blocking_keep_the_records(
    fixture_site, tmp_path, monkeypatch,
) -> None:
    launch_kwargs = PlaywrightEngine._PlaywrightEngine__launch_kwargs  # type: ignore[attr-defined]
    launches: list[object] = []

    def counted_launch_kwargs(engine: Any) -> dict[str, Any]:
        launches.append(engine)
        return launch_kwargs(engine)

    monkeypatch.setattr(PlaywrightEngine, "_PlaywrightEngine__launch_kwargs", counted_launch_kwargs)
    pool = BrowserPool(1)
    try:
        with activate_browser_pool(pool):
            baseline, traffic, budget = await scrape_fixture(tmp_path)
            first_hits = dict(fixture_site.hits)
            # A second target of the same site reuses the browser and its scripts.
            reused, reused_traffic, _ = await scrape_fixture(tmp_path)
    finally:
        await pool.aclose()

    assert len(baseline.data) == PRODUCTS
    hosts = {row["host"]: row for row in traffic["hosts"]}
    assert set(hosts) == {"www.example.test", *THIRD_PARTY}
    first = hosts["www.example.test"]
    # Catalog, app.js and its beacon are sent; the stylesheet is blocked.
    assert (first["third_party"], first["requests"], first["blocked"]) == (False, 3, 1)
    types = first["resource_types"]
    assert {name: (row["requests"], row["blocked"]) for name, row in types.items()} == {
        "document": (1, 0), "script": (1, 0), "xhr": (1, 0), "other": (0, 1),
    }
    assert types["document"]["bytes"] > len(PAGES["www.example.test", "/catalog"][1])
    assert first["bytes"] > len(PAGES["www.example.test", "/catalog"][1])
    for host in THIRD_PARTY:
        assert hosts[host]["third_party"] is True
        assert hosts[host]["requests"] == first_hits[host] == 1
        assert hosts[host]["bytes"] > 0
    assert (traffic["third_party"]["requests"], traffic["cached"]) == (3, 0)
    assert traffic["requests"] == budget.requests == sum(first_hits.values())

    assert len(launches) == 1
    assert reused.data == baseline.data
    # app.js and the third-party tag come from the run's cache and still run:
    # both beacons they send are requested again.
    assert reused_traffic["cached"] == 2
    assert reused_traffic["resource_types"]["script"]["requests"] == 0
    assert reused_traffic["requests"] == traffic["requests"] - 2
    assert fixture_site.hits["tags.example-ads.test"] == 1
    assert fixture_site.hits["collect.example-metrics.test"] == 2
    assert fixture_site.hits["www.example.test"] == 3 + 2

    fixture_site.hits.clear()
    blocked, traffic, _ = await scrape_fixture(
        tmp_path, block_third_party=True, block_url_patterns=["*/api/beacon?*"],
    )

    assert blocked.data == baseline.data
    assert traffic["third_party"]["requests"] == 0
    assert all(fixture_site.hits[host] == 0 for host in THIRD_PARTY)
    hosts = {row["host"]: row for row in traffic["hosts"]}
    # The tag script and the iframe are aborted; the tag's beacon is never issued.
    assert hosts["tags.example-ads.test"]["blocked"] == 1
    assert hosts["widgets.example-ads.test"]["blocked"] == 1
    assert "collect.example-metrics.test" not in hosts
    # The catalog and app.js are sent; the stylesheet and the first-party beacon are not.
    assert (hosts["www.example.test"]["requests"], hosts["www.example.test"]["blocked"]) == (2, 2)
    assert fixture_site.hits["www.example.test"] == 2


@pytest.mark.parametrize("allow", [True, False])
async def test_allow_listed_cdn_still_renders_the_items(fixture_site, tmp_path, allow: bool) -> None:
    browser: dict[str, Any] = {"block_third_party": True}
    if allow:
        browser["third_party_allow_hosts"] = ["example-cdn.test"]

    result, traffic, _ = await scrape_fixture(tmp_path, "/cdn-catalog", **browser)

    assert len(result.data) == (PRODUCTS if allow else 0)
    assert fixture_site.hits["static.example-cdn.test"] == int(allow)
    assert fixture_site.hits["tags.example-ads.test"] == 0
    assert traffic["third_party"]["requests"] == int(allow)


async def test_click_pagination_uses_the_visible_control_and_waits_for_a_refilled_grid(
    fixture_site, tmp_path,
) -> None:
    result, _, _ = await scrape_fixture(
        tmp_path, "/click-catalog", pagination={"mode": "click", "next": "a.next", "max_pages": 9},
    )

    assert [row["name"] for row in result.data] == ["Item 1", "Item 2", "Item 3"]
    assert result.pagination_stop_reason == "exhausted"


@pytest.mark.parametrize("stop", ["load", "before-items", "after-items"])
async def test_a_page_that_stops_answering_is_scraped_again_in_full(
    fixture_site, tmp_path, monkeypatch, stop,
) -> None:
    monkeypatch.setattr(browser_session, "_ANSWER_SECONDS", 1)

    result, _, budget = await scrape_fixture(
        tmp_path, f"/stuck-catalog?stop={stop}",
        pagination={"mode": "click", "next": "a.next", "max_pages": 9},
        attempts=2, wait_ms=1000, timeout_ms=5000,
    )

    assert fixture_site.unanswered == 1
    # Not only the pages the first browser had captured, which look like a whole catalogue.
    assert [row["name"] for row in result.data] == ["Item 1", "Item 2", "Item 3"]
    assert result.pagination_stop_reason == "exhausted"
    # Three pages of 100 kB: the first browser's pages do not count against the run's limit.
    assert 300_000 < budget.fetched_bytes < 400_000


@pytest.mark.skipif(
    not Path("/proc/self/coredump_filter").exists(), reason="needs Linux's coredump_filter"
)
async def test_a_crashed_renderer_is_reported_at_once_where_core_dumps_are_allowed(
    fixture_site, tmp_path, monkeypatch,
) -> None:
    # As in a container or under a service manager: only the hard limit holds
    # a dump back, and a core file would land in the working directory.
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    dump_filter = Path("/proc/self/coredump_filter")
    selected = int(dump_filter.read_text(), 16)
    resource.setrlimit(resource.RLIMIT_CORE, (hard, hard))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(browser_session, "_core_dumps_discarded", False)
    session = browser_session.BrowserSession(PlayWrightFetcher)
    budget = RunBudget(
        max_duration_seconds=45,
        max_fetched_bytes=10_000_000,
        max_extracted_records=1000,
        max_serialized_result_bytes=1_000_000,
        max_browser_debug_bytes=1_000_000,
    )
    reported = False

    async def crash(page: Any) -> None:
        nonlocal reported
        crashed = asyncio.Event()
        page.on("crash", lambda _: crashed.set())
        cdp = await page.context.new_cdp_session(page)
        pending = asyncio.ensure_future(cdp.send("Page.crash"))
        try:
            # Milliseconds when nothing is dumped; half a minute and more when
            # the kernel writes out the renderer's address space first.
            await asyncio.wait_for(crashed.wait(), 5)
            reported = True
        finally:
            pending.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await pending
        raise RuntimeError("renderer crashed")

    try:
        with pytest.raises((RuntimeError, httpx.NetworkError)):
            await session.fetch(
                "http://www.example.test/catalog",
                {"headless": True, "page_action": crash},
                browser_debug.RouteGuard(budget=budget),
                budget=budget,
            )
    finally:
        await session.aclose()
        resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))
        dump_filter.write_text(hex(selected))

    assert reported
    assert not list(tmp_path.glob("core*"))


def _child_processes(pid: int | str) -> list[int]:
    return [
        int(child)
        for children in Path(f"/proc/{pid}/task").glob("*/children")
        for child in children.read_text().split()
    ]


@pytest.mark.parametrize("hung", ["browser", "driver"])
async def test_a_cancelled_fetch_ends_when_the_browser_or_its_driver_hangs(
    fixture_site, monkeypatch, hung: str,
) -> None:
    monkeypatch.setattr(browser_session, "_CLOSE_SECONDS", 1)
    session = browser_session.BrowserSession(PlayWrightFetcher)
    frozen = asyncio.Event()
    driver = browser = 0

    async def freeze(page: Any) -> Any:
        nonlocal driver, browser
        driver = next(
            pid for pid in _child_processes("self")
            if b"run-driver" in Path(f"/proc/{pid}/cmdline").read_bytes()
        )
        [browser] = _child_processes(driver)
        os.kill(browser if hung == "browser" else driver, signal.SIGSTOP)
        frozen.set()
        await page.evaluate("1")
        return page

    fetch = asyncio.ensure_future(session.fetch(
        "http://www.example.test/catalog",
        {"headless": True, "page_action": freeze},
        browser_debug.RouteGuard(),
    ))
    try:
        await asyncio.wait_for(frozen.wait(), 30)
        fetch.cancel()
        await asyncio.wait((fetch,), timeout=15)
        assert fetch.cancelled()
        await asyncio.wait_for(session.aclose(), 15)
        for _ in range(100):
            if not any(Path(f"/proc/{pid}").exists() for pid in (driver, browser)):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the driver or its browser outlived the fetch")
    finally:
        for pid in filter(None, (browser, driver)):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
