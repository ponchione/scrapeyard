"""One target's browser lifetime, using the pinned Scrapling engine settings."""

from __future__ import annotations

import asyncio
import logging
import os
import resource
import signal
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager, suppress
from contextvars import copy_context
from pathlib import Path
from typing import Any, TypeVar, cast

import httpx
from camoufox.async_api import AsyncCamoufox
from scrapling import PlayWrightFetcher
from scrapling.engines.camo import CamoufoxEngine
from scrapling.engines.pw import PlaywrightEngine
from scrapling.engines.toolbelt.custom import StatusText

from scrapeyard.common.async_tools import await_cleanup, cancel_task_nowait, shield
from scrapeyard.common.budgets import BudgetExceeded, RunBudget
from scrapeyard.common.run_threads import run_thread_work
from scrapeyard.common.traffic import url_site
from scrapeyard.engine.asset_cache import AssetCache, CachedAsset
from scrapeyard.engine.basic_fetch import generate_convincing_referer
from scrapeyard.engine.domain_guard import admit_page
from scrapeyard.engine.scrape_models import (
    CLICK_PAGINATION_ATTRIBUTE,
    ClickPaginationResult,
    ClickPaginationSpec,
    ClickSnapshot,
    ScrapeStop,
    build_html_response,
    utf8_byte_length,
)
from scrapeyard.engine.url_guard import UnsafeURLError, URLResolutionError, assert_public_url
from scrapeyard.engine.url_verdicts import assert_public_url_in_run

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# In-page check interval while waiting for a clicked page to render different items.
_CLICK_CHANGE_POLL_MS = 50
# Pause before re-arming the wait when a click navigation replaced the document.
_CLICK_NAVIGATION_RETRY_MS = 250
# Bound the wait for a grid that a click emptied to fill again.
_CLICK_REFILL_TIMEOUT_MS = 10_000
# Bound the actionability wait before falling back to dispatching the click.
_CLICK_ACTIONABLE_TIMEOUT_MS = 10_000
# After a click has changed the items, the configured wait ends early once the
# document has not changed, with no page request in flight, for this long.
_CLICK_SETTLE_QUIET_MS = 250
# Requests that only style or decorate the page and never carry its content.
_PRESENTATION_RESOURCE_TYPES = frozenset({
    "font", "image", "manifest", "media", "stylesheet", "texttrack",
})

# Count DOM mutations anywhere in the document; the handle keeps the observer.
_OBSERVE_MUTATIONS_SCRIPT = """() => {
    const state = {mutations: 0};
    state.observer = new MutationObserver(records => { state.mutations += records.length; });
    state.observer.observe(document, {
        subtree: true, childList: true, attributes: true, characterData: true,
    });
    return state;
}"""

# Hash the current page items (or the body when no item selector is set) in the
# page, so change detection never transfers the rendered document to Python.
_ITEM_FINGERPRINT_SCRIPT = """([query, type]) => {
    let nodes = [];
    try {
        if (!query) {
            nodes = document.body ? [document.body] : [];
        } else if (type === 'xpath') {
            const found = document.evaluate(
                query, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
            for (let i = 0; i < found.snapshotLength; i++) nodes.push(found.snapshotItem(i));
        } else {
            nodes = Array.from(document.querySelectorAll(query));
        }
    } catch (error) {
        nodes = document.body ? [document.body] : [];
    }
    let hash = 2166136261 >>> 0;
    for (const node of nodes) {
        const href = node.getAttribute ? (node.getAttribute('href') || '') : '';
        const text = (node.textContent || '') + '\\u0001' + href + '\\u0002';
        for (let i = 0; i < text.length; i++) {
            hash ^= text.charCodeAt(i);
            hash = Math.imul(hash, 16777619) >>> 0;
        }
    }
    return {count: nodes.length, hash: hash.toString(16)};
}"""

# Resolve with the new fingerprint once it differs from the previous one.
_ITEMS_CHANGED_SCRIPT = f"""([query, type, count, hash]) => {{
    const current = ({_ITEM_FINGERPRINT_SCRIPT})([query, type]);
    return current.count !== count || current.hash !== hash ? current : null;
}}"""

# Both pinned Chromium builds stop after 20 redirects. Pin Firefox to that same
# ceiling; reserve the entire chain before releasing an intercepted request.
_MAX_REDIRECTS = 20
# Responses after which the browser issues another request in the same chain.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


# Bound the wait for byte counts and asset-cache stores of finished requests.
_SIZES_SETTLE_SECONDS = 0.5
# Releasing a page takes milliseconds. A renderer that stops answering can
# leave one of the context's calls unanswered while the driver stays connected
# (seen with Chromium 145 while the kernel was dumping the core of a crashed
# renderer: set_offline never returned). Past this bound the whole browser
# session is stopped instead.
_PAGE_RELEASE_SECONDS = 10
# How long a browser may take to close, or to end a cancelled fetch, before it
# is killed.
_CLOSE_SECONDS = 10
# How long a browser may take to answer a call Playwright gives no timeout, on
# top of any wait the call includes. Answers take milliseconds.
_ANSWER_SECONDS = 30


_core_dumps_discarded = False


def _discard_core_dumps() -> None:
    """Keep this process and the browsers it starts from dumping core.

    Chromium learns that a renderer died when the renderer's process exits,
    and a crashed process does not exit until the kernel has finished its core
    dump. A renderer maps about 1.4 TiB of address space: piped to
    systemd-coredump, the dump of a small page took 219 seconds, with the page
    unanswered all the while (TD-71). Both settings are inherited by every
    process started afterwards.
    """
    global _core_dumps_discarded
    if _core_dumps_discarded:
        return
    _core_dumps_discarded = True
    # A soft limit of 1 is the one value the kernel honours when core_pattern
    # names a program: it aborts the dump, where it ignores 0. It is also too
    # small for a core file.
    with suppress(OSError, ValueError):
        _, hard = resource.getrlimit(resource.RLIMIT_CORE)
        soft = 1 if hard == resource.RLIM_INFINITY else min(1, hard)
        resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))
    # Anything that dumps all the same carries no memory, only headers.
    with suppress(OSError):
        Path("/proc/self/coredump_filter").write_text("0")


def _chain_root(request: Any) -> Any:
    while request.redirected_from is not None:
        request = request.redirected_from
    return request


class _ReleasedRoute:
    """Apply the run budget and asset cache at the existing guard's continue boundary."""

    __slots__ = ("_route", "_state", "request")

    def __init__(self, route: Any, state: _FetchState) -> None:
        self._route = route
        self._state = state
        self.request = route.request

    async def abort(self, *args: Any, **kwargs: Any) -> None:
        self._state.observe_abort(self.request)
        await self._route.abort(*args, **kwargs)

    async def continue_(self, **kwargs: Any) -> None:
        asset = self._state.cached_asset(self.request)
        if asset is not None:
            # Every guard admitted the request; answer it without the network.
            await self._route.fulfill(status=asset.status, headers=asset.headers, body=asset.body)
            return
        await self._state.reserve(self.request)
        await self._route.continue_(**kwargs)


# Responses that carry no body even when they declare a Content-Length.
_BODYLESS_STATUSES = frozenset({204, 304})


def _declared_response_bytes(response: Any) -> int | None:
    """Estimate received bytes from a response's headers, or None without a length.

    The header block is estimated from its lines; the body is the declared,
    encoded Content-Length. Reading both from the response event needs no
    driver round trip, unlike ``request.sizes()`` (about 0.4 ms each).
    """
    headers = response.headers
    # Status line and blank line, then one "name: value" line per header.
    header_bytes = 19 + sum(len(name) + len(value) + 4 for name, value in headers.items())
    if response.status in _BODYLESS_STATUSES or response.request.method == "HEAD":
        return header_bytes
    length = headers.get("content-length", "").strip()
    return header_bytes + int(length) if length.isascii() and length.isdigit() else None


async def _received_bytes(request: Any) -> int:
    """Response header and encoded body bytes the browser reports for *request*."""
    sizes = await request.sizes()
    return sum(max(0, int(sizes.get(name) or 0)) for name in (
        "responseHeadersSize", "responseBodySize",
    ))


async def _close_resource(resource: Any, browser: Any) -> None:
    try:
        await resource.close()
    except Exception:
        # Rebrowser raises on context.close() after a browser disconnect.
        # The remaining stack must still stop the driver before a retry.
        if browser.is_connected():
            raise


def _kill_driver(manager: Any) -> None:
    """Kill a Playwright driver and the browser it launched."""
    try:
        process = manager._connection._transport._proc
    except AttributeError:
        return  # The driver never started.
    if process.returncode is not None:
        return
    driver = process.pid
    browsers: list[str] = []
    with suppress(OSError):
        browsers = Path(f"/proc/{driver}/task/{driver}/children").read_text().split()
    for browser in browsers:
        # The driver starts each browser as the leader of its own process group.
        with suppress(OSError):
            os.killpg(int(browser), signal.SIGKILL)
    with suppress(OSError):
        os.kill(driver, signal.SIGKILL)


_DENY_DOCUMENT_REQUESTS = """() => {
    if (!document.head) return;
    const meta = document.createElement('meta');
    meta.httpEquiv = 'Content-Security-Policy';
    meta.content = "default-src 'none'";
    document.head.prepend(meta);
}"""


async def _deny_frame_requests(frame: Any) -> None:
    if not frame.is_detached():
        await asyncio.wait_for(frame.evaluate(_DENY_DOCUMENT_REQUESTS), timeout=1)


async def _close_page(page: Any, browser: Any) -> None:
    try:
        # Native keepalive can escape offline routing during pagehide. Deny new
        # document requests before firing unload handlers, including in frames.
        # This is best effort per frame: a frame that is navigating or busy must
        # not stop the others, and the page closes either way, so a failure here
        # must not fail a fetch that already succeeded.
        if browser.is_connected() and not page.is_closed():
            outcomes = await asyncio.gather(
                *(_deny_frame_requests(frame) for frame in page.frames),
                return_exceptions=True,
            )
            skipped = [
                type(outcome).__name__ for outcome in outcomes if isinstance(outcome, BaseException)
            ]
            if skipped:
                logger.debug("Closing page without request denial in frames: %s", skipped)
    finally:
        await _close_resource(page, browser)


class _FetchState:
    """Per-fetch route, traffic, asset-cache, and page-teardown coordinator."""

    def __init__(
        self,
        *,
        context: Any,
        budget: RunBudget | None,
        site: str | None,
        assets: AssetCache | None,
    ) -> None:
        self.context = context
        self.browser = context.browser
        self.budget = budget
        self.site = site
        self.assets = assets
        self.traffic = budget.traffic if budget is not None else None
        # Playwright's dispatcher survives page fetches and inherits the context
        # of its creation. Bind each route to THIS page's budget/diagnostics.
        self.route_context = copy_context()
        # Requests issued per redirect chain that still holds its reservation.
        self.chains: dict[Any, int] = {}
        self.releasing: set[asyncio.Future[None]] = set()
        self.route_error: BaseException | None = None
        self.sizing: set[asyncio.Future[int]] = set()
        self.unsized: set[Any] = set()
        self.storing: set[asyncio.Future[None]] = set()
        # Requests answered from the asset cache: nothing was sent or received.
        self.served: set[Any] = set()
        self.page: Any = None
        self._page_close_lock = asyncio.Lock()
        self._closed_pages: set[int] = set()
        self._listeners: tuple[tuple[str, Callable[[Any], None]], ...] = (
            ("request", self.observe_request),
            ("response", self.observe_response),
            ("requestfinished", self.observe_finished),
            ("requestfailed", self.release_chain),
        )

    async def reserve(self, request: Any) -> None:
        if self.budget is not None:
            await self.budget.reserve_requests(_MAX_REDIRECTS + 1)
            self.chains[request] = 1
            self.budget.traffic.request(request.url, self.site, request.resource_type)

    def observe_abort(self, request: Any) -> None:
        if self.traffic is not None:
            self.traffic.blocked(request.url, self.site, request.resource_type)

    def cached_asset(self, request: Any) -> CachedAsset | None:
        asset = self.assets.lookup(self.site, request) if self.assets is not None else None
        if asset is not None:
            self.served.add(request)
            if self.traffic is not None:
                self.traffic.cached(request.url, self.site, request.resource_type)
        return asset

    def release_chain(self, request: Any) -> None:
        # A chain that ended cannot redirect again: return its unused
        # capacity now, so long fetches do not hold it until they finish.
        issued = self.chains.pop(_chain_root(request), None)
        if self.budget is not None and issued is not None:
            released = asyncio.ensure_future(
                self.budget.settle_requests(_MAX_REDIRECTS + 1, issued)
            )
            self.releasing.add(released)
            released.add_done_callback(self.releasing.discard)

    def observe_request(self, request: Any) -> None:
        if request.redirected_from is None:
            return
        root = _chain_root(request)
        if root in self.chains:
            self.chains[root] += 1
            if self.traffic is not None:
                self.traffic.request(request.url, self.site, request.resource_type)

    def _record_received(self, request: Any, sized: asyncio.Future[int]) -> None:
        self.sizing.discard(sized)
        if self.traffic is not None and not sized.cancelled() and sized.exception() is None:
            self.traffic.received(request.url, self.site, sized.result(), request.resource_type)

    def observe_response(self, response: Any) -> None:
        if response.request in self.served:
            self.served.discard(response.request)
            return
        if response.status not in _REDIRECT_STATUSES:
            self.release_chain(response.request)
        if self.assets is not None and self.assets.wants(self.site, response):
            stored = asyncio.ensure_future(self.assets.store(self.site, response))
            self.storing.add(stored)
            stored.add_done_callback(self.storing.discard)
        if self.traffic is None:
            return
        declared = _declared_response_bytes(response)
        if declared is not None:
            self.traffic.received(response.url, self.site, declared, response.request.resource_type)
        else:
            # Chunked bodies declare no length; ask the browser once they finish.
            self.unsized.add(response.request)

    def observe_finished(self, request: Any) -> None:
        if request not in self.unsized:
            return
        self.unsized.discard(request)
        sized = asyncio.ensure_future(_received_bytes(request))
        self.sizing.add(sized)
        sized.add_done_callback(lambda done: self._record_received(request, done))

    async def close_page_once(self, target_page: Any) -> None:
        page_id = id(target_page)
        async with self._page_close_lock:
            if page_id in self._closed_pages:
                return
            await _close_page(target_page, self.browser)
            self._closed_pages.add(page_id)

    def attach_listeners(self) -> None:
        for event, handler in self._listeners:
            self.context.on(event, handler)

    def detach_listeners(self) -> None:
        for event, handler in self._listeners:
            self.context.remove_listener(event, handler)

    async def settle_background_tasks(self) -> None:
        if self.sizing or self.storing:
            await asyncio.wait(self.sizing | self.storing, timeout=_SIZES_SETTLE_SECONDS)

    async def finalize_reservations(self, *, stopped: bool) -> None:
        unsettled: list[asyncio.Future[Any]] = [*self.sizing, *self.storing]
        for pending in unsettled:
            pending.cancel()
        try:
            if self.releasing:
                await await_cleanup(
                    asyncio.gather(*self.releasing, return_exceptions=True)
                )
        finally:
            if self.budget is not None and stopped:
                await await_cleanup(
                    self.budget.settle_requests(
                        (_MAX_REDIRECTS + 1) * len(self.chains),
                        sum(self.chains.values()),
                    )
                )


class BrowserSession:
    """Reuse a context, but create a fresh page and callbacks for every fetch."""

    def __init__(self, fetcher_cls: Any, *, assets: AssetCache | None = None) -> None:
        self.fetcher_cls = fetcher_cls
        self._stack = AsyncExitStack()
        # Playwright's context manager, which owns the driver process.
        self._driver: Any = None
        self._context: Any = None
        self._assets = assets
        # Requests the route guard handled since the browser opened.
        self.routed_requests = 0
        # Whether the current fetch's browser was killed for not answering.
        self._unanswered = False
        # Rendered HTML the current fetch has charged to the run's budget.
        self._captured_bytes = 0

    @property
    def disconnected(self) -> bool:
        """True when the browser went away after the session opened it."""
        return self._context is not None and not self._context.browser.is_connected()

    async def aclose(self) -> None:
        self._context = None
        self.routed_requests = 0
        stack, self._stack = self._stack, AsyncExitStack()
        closing = asyncio.ensure_future(stack.aclose())
        if await self._ends(closing):
            try:
                await closing
            except Exception:
                # A browser that was already killed cannot be closed.
                if not self._unanswered:
                    raise

    async def _ends(self, work: asyncio.Future[Any]) -> bool:
        """Wait for *work* to end, killing the browser when it takes too long.

        Closing a browser, and even cancelling one of its calls, waits for its
        driver to answer. A browser or driver that hangs never does, and the
        run would hold its worker for good.
        """
        await asyncio.wait((work,), timeout=_CLOSE_SECONDS)
        if work.done():
            return True
        logger.warning("Browser did not stop within %ss; killing it", _CLOSE_SECONDS)
        _kill_driver(self._driver)
        # Its unanswered calls fail once the driver's pipe closes.
        await asyncio.wait((work,), timeout=_CLOSE_SECONDS)
        cancel_task_nowait(work)
        return False

    @contextmanager
    def answers_within(self, wait_ms: float = 0) -> Iterator[None]:
        """Kill the browser when the calls made inside are not answered in time.

        A page stuck on a synchronous request leaves evaluate() and its like
        waiting for good, and cancelling them waits as well. Killing the driver
        fails them, and the fetch then ends as a lost connection, which the
        target's retry policy repeats with a new browser.
        """
        def kill() -> None:
            logger.warning("Browser did not answer within %ss; killing it", _ANSWER_SECONDS)
            self._unanswered = True
            _kill_driver(self._driver)

        timer = asyncio.get_running_loop().call_later(_ANSWER_SECONDS + wait_ms / 1000, kill)
        try:
            yield
        finally:
            timer.cancel()

    async def _open(self, engine: Any) -> None:
        _discard_core_dumps()
        if self.fetcher_cls is PlayWrightFetcher:
            if not engine.stealth or engine.real_chrome:
                from playwright import async_api
                runtime_manager: Any = async_api.async_playwright()
            else:
                from rebrowser_playwright.async_api import async_playwright
                runtime_manager = async_playwright()

            # Register before startup: cancellation can interrupt __aenter__
            # after the driver starts, before enter_async_context would own it.
            self._stack.push_async_exit(runtime_manager)
            self._driver = runtime_manager
            runtime = await runtime_manager.__aenter__()
            if engine.cdp_url:
                browser = await runtime.chromium.connect_over_cdp(engine._cdp_url_logic())
                # Stopping the driver disconnects CDP; never close the remote browser.
            else:
                # Scrapling asks for Chromium's sandbox on its stealth path
                # only, and Playwright starts Chromium with --no-sandbox
                # unless it is asked for (TD-73).
                launch_options = {
                    **engine._PlaywrightEngine__launch_kwargs(),
                    "chromium_sandbox": True,
                }
                browser = await runtime.chromium.launch(**launch_options)
                self._stack.push_async_callback(_close_resource, browser, browser)
            options = engine._PlaywrightEngine__context_kwargs()
        else:
            firefox_options = engine._get_camoufox_options()
            # Scrapling 0.2 names the inverse of Camoufox 0.5's option.
            firefox_options["block_webgl"] = not firefox_options.pop("allow_webgl")
            firefox_options["firefox_user_prefs"] = {
                **firefox_options.get("firefox_user_prefs", {}),
                "network.http.redirection-limit": _MAX_REDIRECTS,
                "network.websocket.max-connections": 0,
                "dom.fetchKeepalive.enabled": False,
            }
            manager = cast(Any, AsyncCamoufox)(**firefox_options)
            self._stack.push_async_exit(manager)
            self._driver = manager
            browser = await manager.__aenter__()
            options = {}
        context = await browser.new_context(**{**options, "service_workers": "block"})
        self._stack.push_async_callback(_close_resource, context, browser)
        # No scrape requires a live socket. Omitting connect_to_server prevents
        # the handshake as well as messages, including sockets opened in frames.
        await context.route_web_socket("**/*", lambda socket: socket.close())
        # Camoufox evaluates init scripts in an isolated realm. CSP changes the
        # shared document's native policy, so page/worker code cannot bypass it
        # by using the main realm's original constructors. Firefox's script event
        # covers parser execution before the document-start observer runs.
        await context.add_init_script("""
            (() => {
                const install = () => {
                    if (!document.head) return false;
                    const meta = document.createElement('meta');
                    meta.httpEquiv = 'Content-Security-Policy';
                    meta.content = "worker-src 'none'; connect-src http: https:";
                    document.head.prepend(meta);
                    return true;
                };
                if (!install()) {
                    const observer = new MutationObserver(() => {
                        if (install()) observer.disconnect();
                    });
                    observer.observe(document, {childList: true, subtree: true});
                    document.addEventListener('beforescriptexecute', () => {
                        if (install()) observer.disconnect();
                    }, {once: true, capture: true});
                }
            })();
        """)
        self._context = context

    async def _capture_html(self, page: Any, budget: RunBudget | None) -> str:
        if budget is None:
            with self.answers_within():
                return cast(str, await page.content())
        # Bound the browser-to-Python HTML message before constructing the
        # parser. This counts rendered UTF-8 HTML, not wire bytes; browsers
        # have already received and rendered the document.
        with self.answers_within():
            captured = await page.evaluate("""limit => {
                let html = document.doctype
                    ? new XMLSerializer().serializeToString(document.doctype) + '\\n' : '';
                if (document.documentElement) html += document.documentElement.outerHTML;
                const bytes = new TextEncoder().encode(html).byteLength;
                return {bytes, html: bytes <= limit ? html : null};
            }""", budget.remaining_fetched_bytes)
        content = captured["html"]
        size = utf8_byte_length(content) if content is not None else captured["bytes"]
        await budget.consume_fetched_bytes(size)
        self._captured_bytes += size
        assert content is not None
        return cast(str, content)

    async def _capture_snapshot(
        self,
        builder: Callable[[str, dict[str, Any]], _T],
        page: Any,
        response_kwargs: dict[str, Any],
        budget: RunBudget | None,
    ) -> _T:
        """Build a response or snapshot from the page as it is now rendered."""
        content = await self._capture_html(page, budget)
        # Parsing and compression are CPU-bound; keep them off the event loop.
        return await run_thread_work(
            builder, content, {**response_kwargs, "url": page.url}, run_budget=budget,
        )

    @staticmethod
    def _locator_query(query: str, selector_type: str) -> str:
        return f"xpath={query}" if selector_type == "xpath" else query

    async def _next_control(self, page: Any, spec: ClickPaginationSpec) -> Any | None:
        candidates = page.locator(self._locator_query(spec.next_query, spec.next_type))
        with self.answers_within():
            for control in await candidates.all():
                if (
                    await control.is_visible()
                    and await control.is_enabled()
                    and await control.get_attribute("aria-disabled") != "true"
                ):
                    return control
        return None

    async def _item_fingerprint(self, page: Any, spec: ClickPaginationSpec) -> tuple[int, str]:
        with self.answers_within():
            value = await page.evaluate(
                _ITEM_FINGERPRINT_SCRIPT, [spec.item_query, spec.item_type or "css"],
            )
        return int(value["count"]), str(value["hash"])

    async def _wait_for_changed_items(
        self,
        page: Any,
        spec: ClickPaginationSpec,
        previous: tuple[int, str],
        timeout_ms: float,
        budget: RunBudget | None,
    ) -> tuple[int, str] | None:
        """Return the new item fingerprint, or None when the page never changed."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout_ms, _CLICK_CHANGE_POLL_MS) / 1000
        while True:
            if budget is not None:
                budget.check_deadline()
            wait_ms = (deadline - loop.time()) * 1000
            if budget is not None:
                wait_ms = min(wait_ms, budget.remaining_seconds * 1000)
            try:
                # A page that stopped answering outlasts this timeout too.
                with self.answers_within(wait_ms):
                    changed = await page.wait_for_function(
                        _ITEMS_CHANGED_SCRIPT,
                        arg=[spec.item_query, spec.item_type or "css", *previous],
                        polling=_CLICK_CHANGE_POLL_MS,
                        timeout=max(wait_ms, 1),
                    )
                    value = await changed.json_value()
                    await changed.dispose()
                return int(value["count"]), str(value["hash"])
            except Exception as exc:
                # Stealth Chromium ships its own Playwright build, so match by name.
                if type(exc).__name__ == "TimeoutError":
                    if budget is not None:
                        budget.check_deadline()
                    return None
                if self._unanswered:
                    raise
                # A click can navigate; the old execution context disappears
                # until the next document is ready.
                if loop.time() >= deadline:
                    return None
                await page.wait_for_timeout(_CLICK_NAVIGATION_RETRY_MS)

    @staticmethod
    async def _settle_after_click(page: Any, wait_ms: float, in_flight: set[Any]) -> None:
        """Apply the configured wait to a clicked page, ending it once the page settles.

        The wait lets late content (prices, availability, images) render after
        the items change. That content arrives through a request or a DOM
        update, so the wait ends early only after the whole document has gone
        _CLICK_SETTLE_QUIET_MS without a change while no page request was in
        flight (images, fonts and other presentation requests aside). A page
        that keeps changing, or cannot be observed, waits the full time, as it
        did before.
        """
        if wait_ms <= 0:
            return
        if wait_ms <= _CLICK_SETTLE_QUIET_MS:
            await page.wait_for_timeout(wait_ms)
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_ms / 1000
        observer: Any = None
        try:
            observer = await page.evaluate_handle(_OBSERVE_MUTATIONS_SCRIPT)
            seen = 0
            # Measured from the first quiet check, so activity that ended just
            # after the previous check still gets the whole quiet period.
            quiet_since: float | None = None
            while (remaining := deadline - loop.time()) > 0:
                await asyncio.sleep(min(_CLICK_CHANGE_POLL_MS / 1000, remaining))
                mutations = await observer.evaluate("state => state.mutations")
                now = loop.time()
                if mutations != seen or in_flight:
                    seen = mutations
                    quiet_since = None
                elif quiet_since is None:
                    quiet_since = now
                elif (now - quiet_since) * 1000 >= _CLICK_SETTLE_QUIET_MS:
                    break
        except Exception:
            # A navigation replaced the document, and its observer with it.
            remaining = deadline - loop.time()
            if remaining > 0:
                await page.wait_for_timeout(remaining * 1000)
            return
        finally:
            if observer is not None:
                with suppress(Exception):
                    await observer.evaluate("state => state.observer.disconnect()")
                with suppress(Exception):
                    await observer.dispose()

    @staticmethod
    async def _activate_control(control: Any, timeout_ms: float) -> None:
        """Click like a user; if an overlay intercepts it, dispatch the click on the control."""
        try:
            await control.click(timeout=min(timeout_ms, _CLICK_ACTIONABLE_TIMEOUT_MS))
        except Exception as exc:
            # Stealth Chromium ships its own Playwright build, so match by name.
            if type(exc).__name__ != "TimeoutError":
                raise
            # Sticky banners and signup overlays commonly cover footer pagination.
            # Client-side routers handle the element's click event either way.
            await control.dispatch_event("click")

    async def _click_through_pages(
        self,
        page: Any,
        engine: Any,
        response_kwargs: dict[str, Any],
        budget: RunBudget | None,
        spec: ClickPaginationSpec,
        *,
        allow_unresolved_dns: bool = True,
    ) -> ClickPaginationResult:
        # Page requests in flight, so the post-click wait can tell when the
        # rendered page is still loading content.
        in_flight: set[Any] = set()

        def started(request: Any) -> None:
            if request.resource_type not in _PRESENTATION_RESOURCE_TYPES:
                in_flight.add(request)

        def ended(request: Any) -> None:
            in_flight.discard(request)

        listeners = (("request", started), ("requestfinished", ended), ("requestfailed", ended))
        for event, listener in listeners:
            page.on(event, listener)
        try:
            return await self._click_pages(
                page,
                engine,
                response_kwargs,
                budget,
                spec,
                in_flight,
                allow_unresolved_dns=allow_unresolved_dns,
            )
        finally:
            for event, listener in listeners:
                page.remove_listener(event, listener)

    async def _click_pages(
        self,
        page: Any,
        engine: Any,
        response_kwargs: dict[str, Any],
        budget: RunBudget | None,
        spec: ClickPaginationSpec,
        in_flight: set[Any],
        *,
        allow_unresolved_dns: bool,
    ) -> ClickPaginationResult:
        pages: list[ClickSnapshot] = []
        previous = await self._item_fingerprint(page, spec)
        seen = {previous}
        validated_url: Any = page.url
        timeout_ms = float(engine.timeout)
        for _ in range(spec.max_pages - 1):
            if budget is not None:
                budget.check_deadline()
            control = await self._next_control(page, spec)
            if control is None:
                return ClickPaginationResult(pages=pages, stop_reason="exhausted")
            try:
                # Each clicked page is a top-level page for the domain guard.
                await admit_page(page.url)
            except ScrapeStop as stop:
                return ClickPaginationResult(
                    pages=pages, stop_reason=stop.pagination_stop_reason, stop_detail=str(stop),
                )
            try:
                await self._activate_control(control, timeout_ms)
                changed = await self._wait_for_changed_items(
                    page, spec, previous, timeout_ms, budget,
                )
                if changed is None:
                    return ClickPaginationResult(pages=pages, stop_reason="repeated_page")
                if spec.item_query is not None and changed[0] == 0:
                    # A grid is often emptied before its next items arrive.
                    await self._wait_for_changed_items(
                        page, spec, changed, min(timeout_ms, _CLICK_REFILL_TIMEOUT_MS), budget,
                    )
                with suppress(Exception):
                    await page.wait_for_load_state("domcontentloaded")
                if engine.wait_selector:
                    with suppress(Exception):
                        await page.locator(engine.wait_selector).first.wait_for(
                            state=engine.wait_selector_state,
                        )
                with self.answers_within(engine.wait):
                    await self._settle_after_click(page, engine.wait, in_flight)
                current_url = page.url
                if current_url != validated_url:
                    await assert_public_url_in_run(
                        assert_public_url,
                        current_url if isinstance(current_url, str) else "",
                        run_budget=budget,
                        allow_unresolved=allow_unresolved_dns,
                    )
                    validated_url = current_url
                current = await self._item_fingerprint(page, spec)
            except (BudgetExceeded, asyncio.CancelledError, UnsafeURLError, URLResolutionError):
                raise
            except Exception as exc:
                if self._unanswered:
                    raise
                logger.info("Click pagination stopped: %s", type(exc).__name__)
                return ClickPaginationResult(pages=pages, stop_reason="unknown")
            if spec.item_query is not None and current[0] == 0:
                return ClickPaginationResult(pages=pages, stop_reason="exhausted")
            if current in seen:
                return ClickPaginationResult(pages=pages, stop_reason="repeated_page")
            seen.add(current)
            previous = current
            pages.append(
                await self._capture_snapshot(ClickSnapshot.capture, page, response_kwargs, budget)
            )
        stop_reason = (
            "max_pages" if await self._next_control(page, spec) is not None else "exhausted"
        )
        return ClickPaginationResult(pages=pages, stop_reason=stop_reason)

    def _build_engine(
        self,
        call_kwargs: dict[str, Any],
    ) -> tuple[Any, ClickPaginationSpec | None]:
        kwargs = dict(call_kwargs)
        custom_config = kwargs.pop("custom_config", None) or {}
        click_spec: ClickPaginationSpec | None = kwargs.pop("click_pagination", None)
        engine_cls = PlaywrightEngine if self.fetcher_cls is PlayWrightFetcher else CamoufoxEngine
        engine: Any = engine_cls(
            **kwargs,
            adaptor_arguments={**self.fetcher_cls._generate_parser_arguments(), **custom_config},
        )
        return engine, click_spec

    def _make_route_guard(
        self,
        state: _FetchState,
        route_handler: Callable[[Any], Awaitable[None]],
    ) -> Callable[[Any], Awaitable[None]]:
        async def guard(route: Any) -> None:
            self.routed_requests += 1
            try:
                await state.route_context.run(
                    asyncio.ensure_future, route_handler(_ReleasedRoute(route, state)),
                )
            except UnsafeURLError:
                # The existing guard has aborted and recorded this subrequest.
                # Preserve its contract: safe content can still be inspected.
                return
            except BaseException as exc:
                if state.route_error is None:
                    state.route_error = exc
                # Closing a page can release a browser-native request whose
                # frame disappeared before interception. Disable networking
                # before aborting/closing, including unload beacons and icons.
                with suppress(Exception):
                    await state.context.set_offline(True)
                with suppress(Exception):
                    await route.abort()
                if state.page is not None:
                    with suppress(Exception):
                        await state.close_page_once(state.page)

        return guard

    async def _navigate_and_settle(
        self,
        state: _FetchState,
        url: str,
        engine: Any,
        *,
        on_page: Callable[[Any], None] | None = None,
    ) -> tuple[Any, Any, Any]:
        page = await state.context.new_page()
        state.page = page
        if on_page is not None:
            on_page(page)
        page.set_default_navigation_timeout(engine.timeout)
        page.set_default_timeout(engine.timeout)
        final_response = None

        def handle_response(response: Any) -> None:
            nonlocal final_response
            # An iframe's document navigates too; its status is not the page's.
            if (
                response.request.resource_type == "document"
                and response.request.is_navigation_request()
                and response.request.frame.parent_frame is None
            ):
                final_response = response

        page.on("response", handle_response)
        if engine.extra_headers:
            await page.set_extra_http_headers(engine.extra_headers)
        if self.fetcher_cls is PlayWrightFetcher and engine.stealth:
            for script in engine._PlaywrightEngine__stealth_scripts():
                await page.add_init_script(path=script)

        first_response = await page.goto(
            url,
            referer=generate_convincing_referer(url) if engine.google_search else None,
        )
        await page.wait_for_load_state("domcontentloaded")
        if engine.network_idle:
            await page.wait_for_load_state("networkidle")
        if engine.page_action is not None:
            page = await engine.page_action(page)
            state.page = page
        if engine.wait_selector:
            # Preserve Scrapling's optional selector-wait behavior.
            try:
                await page.locator(engine.wait_selector).first.wait_for(
                    state=engine.wait_selector_state
                )
                await page.wait_for_load_state("load")
                await page.wait_for_load_state("domcontentloaded")
                if engine.network_idle:
                    await page.wait_for_load_state("networkidle")
            except Exception:
                logger.info("Optional browser selector wait did not complete")
        if engine.wait and engine.wait > 0:
            await page.wait_for_timeout(engine.wait)
        if state.route_error is not None:
            raise state.route_error
        final_response = final_response or first_response
        if final_response is None:
            raise ValueError("Failed to get a response from the page")
        first_response = first_response or final_response
        return page, first_response, final_response

    async def _capture_fetch_output(
        self,
        state: _FetchState,
        page: Any,
        engine: Any,
        first_response: Any,
        final_response: Any,
        click_spec: ClickPaginationSpec | None,
        *,
        allow_unresolved_dns: bool = True,
    ) -> Any:
        response_kwargs = {
            "status": final_response.status,
            "reason": final_response.status_text or StatusText.get(final_response.status),
            "encoding": "",
            "cookies": {},
            "headers": first_response.headers,
            "request_headers": first_response.request.headers,
            **engine.adaptor_arguments,
        }
        response = await self._capture_snapshot(
            build_html_response, page, response_kwargs, state.budget,
        )
        if click_spec is not None:
            click_result = await self._click_through_pages(
                page,
                engine,
                response_kwargs,
                state.budget,
                click_spec,
                allow_unresolved_dns=allow_unresolved_dns,
            )
            if state.route_error is not None:
                raise state.route_error
            setattr(response, CLICK_PAGINATION_ATTRIBUTE, click_result)
        await state.settle_background_tasks()
        return response

    async def _teardown_fetch(
        self,
        state: _FetchState,
        guard: Callable[[Any], Awaitable[None]],
        fetch_error: BaseException | None,
    ) -> None:
        stopped = False

        async def release_page() -> None:
            if state.browser.is_connected():
                await state.context.set_offline(True)
            # Popups belong to this context and must not outlive a page fetch.
            for owned_page in list(state.context.pages):
                await state.close_page_once(owned_page)
            await state.context.unroute("**/*", guard)
            state.detach_listeners()

        try:
            try:
                await asyncio.wait_for(release_page(), timeout=_PAGE_RELEASE_SECONDS)
            except TimeoutError as exc:
                raise httpx.NetworkError("Browser did not release the page") from exc
            stopped = True
        except BaseException as cleanup_exc:
            # A crashed page/context can reject cleanup RPCs, or never
            # answer them, while its driver is still connected. Stop the
            # whole session before releasing reservations, and preserve
            # the original fetch/budget failure unless teardown was cancelled.
            try:
                await await_cleanup(self.aclose())
            except asyncio.CancelledError:
                stopped = True
                raise
            stopped = True
            if fetch_error is None or isinstance(cleanup_exc, asyncio.CancelledError):
                raise
        finally:
            await state.finalize_reservations(stopped=stopped)

    async def fetch(self, *args: Any, budget: RunBudget | None = None, **kwargs: Any) -> Any:
        """Fetch one page; see ``_fetch``. Cancelling it cannot hang on the browser."""
        self._unanswered = False
        self._captured_bytes = 0
        fetching = asyncio.ensure_future(self._fetch(*args, budget=budget, **kwargs))
        try:
            return await shield(fetching)
        except asyncio.CancelledError:
            cancel_task_nowait(fetching)
            await await_cleanup(self._ends(fetching))
            raise
        except BudgetExceeded:
            raise
        except Exception:
            if budget is not None:
                # The pages it captured are discarded. Charged twice, a long
                # catalogue would exhaust the run's limit on the retry.
                budget.release_fetched_bytes(self._captured_bytes)
            raise

    async def _fetch(
        self,
        url: str,
        call_kwargs: dict[str, Any],
        route_handler: Callable[[Any], Awaitable[None]],
        *,
        budget: RunBudget | None = None,
        site: str | None = None,
        on_page: Callable[[Any], None] | None = None,
        allow_unresolved_dns: bool = True,
    ) -> Any:
        engine, click_spec = self._build_engine(call_kwargs)
        if self.disconnected:
            raise httpx.NetworkError("Browser session disconnected")
        if self._context is None:
            await self._open(engine)

        state = _FetchState(
            context=self._context,
            budget=budget,
            site=site if site is not None else url_site(url),
            assets=self._assets,
        )
        guard = self._make_route_guard(state, route_handler)
        fetch_error: BaseException | None = None
        try:
            state.attach_listeners()
            await state.context.route("**/*", guard)
            await state.context.set_offline(False)
            page, first_response, final_response = await self._navigate_and_settle(
                state,
                url,
                engine,
                on_page=on_page,
            )
            return await self._capture_fetch_output(
                state,
                page,
                engine,
                first_response,
                final_response,
                click_spec,
                allow_unresolved_dns=allow_unresolved_dns,
            )
        except BaseException as exc:
            fetch_error = exc
            if isinstance(exc, (BudgetExceeded, asyncio.CancelledError)):
                raise
            if self._unanswered:
                raise httpx.NetworkError("Browser stopped answering") from exc
            if state.route_error is not None:
                raise state.route_error from exc
            if not state.browser.is_connected():
                raise httpx.NetworkError("Browser session disconnected") from exc
            raise
        finally:
            await self._teardown_fetch(state, guard, fetch_error)
