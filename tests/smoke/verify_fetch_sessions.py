"""Real-browser session checks, run in the container by run_container_browser_smoke.sh.

Both session.public.test and session-other.public.test must resolve to this container.
The loopback destination is deliberately forbidden by the production URL guard.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from scrapling import PlayWrightFetcher, StealthyFetcher

from scrapeyard.common.budgets import BudgetExceeded, BudgetLimitName, RunBudget
from scrapeyard.config.schema import RetryConfig, TargetConfig
from scrapeyard.engine import browser_debug
from scrapeyard.engine.browser_pool import activate_browser_pool
from scrapeyard.engine.browser_session import BrowserSession
from scrapeyard.engine.scraper import scrape_target

ORIGIN = "http://session.public.test:8080"
OTHER = "http://session-other.public.test:8080"


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    requests = []

    def log_message(self, *_args):
        pass

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        type(self).requests.append((path, dict(self.headers)))
        content = '<title>session fixture</title><h1 id="state"></h1>'
        content += "<script>document.querySelector('h1').textContent = localStorage.getItem('gate') || 'empty';"
        if path == "/first":
            content += "localStorage.setItem('gate', 'present');"
        if path == "/second":
            content += "fetch('http://127.0.0.1:8080/private').catch(() => {});"
        content += "</script>"
        payload = content.encode()
        self.send_response(200)
        if path == "/first":
            self.send_header("Set-Cookie", "gate=present; Path=/")
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def page_requests():
    """Requests for the fixture's pages. Chromium also asks for /favicon.ico by itself."""
    return [(path, headers) for path, headers in Fixture.requests if path != "/favicon.ico"]


def budget(duration=30):
    return RunBudget(
        max_duration_seconds=duration, max_fetched_bytes=1_000_000,
        max_extracted_records=100, max_serialized_result_bytes=100_000,
        max_browser_debug_bytes=100_000,
    )


def descendant_commands():
    """Command lines of every process this one started, directly or not."""
    children, commands = {}, {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parent = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(entry.name))
        commands[int(entry.name)] = command.strip()
    found, pending = [], [os.getpid()]
    while pending:
        for child in children.get(pending.pop(), []):
            found.append(commands[child])
            pending.append(child)
    return found


async def verify(fetcher, fetcher_type, data_dir, *, stealth=False):
    Fixture.requests.clear()
    target = TargetConfig.model_validate({
        "url": ORIGIN + "/first", "fetcher": fetcher_type,
        "selectors": {"title": "h1"},
        "browser": {"extra_headers": {"X-Test-Secret": "target-only"}, "stealth": stealth},
    })
    session = BrowserSession(fetcher)
    budgets_seen = []
    decide = browser_debug.RouteGuard.__call__

    async def observed_decision(guard, route):
        budgets_seen.append((route.request.url, guard.budget))
        await decide(guard, route)

    class _FixedSessionPool:
        def __init__(self, owned: BrowserSession) -> None:
            self.session = owned

        async def acquire(self, _target, _proxy_url, _fetcher_cls) -> BrowserSession:
            return self.session

        async def release(self, _session: BrowserSession) -> None:
            return None

    pool = _FixedSessionPool(session)

    async def fetch(url, run_budget):
        page_target = target.model_copy(update={"url": url})
        with activate_browser_pool(pool):  # type: ignore[arg-type]
            return await scrape_target(
                page_target,
                False,
                RetryConfig(max_attempts=2, backoff_max=0),
                adaptive_dir=data_dir,
                budget=run_budget,
            )

    def single_title(result):
        assert result.is_success and len(result.data) == 1, result
        return result.data[0]["title"]

    try:
        with patch.object(browser_debug.RouteGuard, "__call__", observed_decision):
            first_budget, second_budget = budget(), budget()
            first = await fetch(ORIGIN + "/first", first_budget)
            assert single_title(first) == "empty", first
            context = session._context
            browser = context.browser
            second = await fetch(ORIGIN + "/second", second_budget)
            assert single_title(second) == "present", second
            assert session._context is context
            assert not context.pages  # No earlier page callbacks remain alive.
            if fetcher is PlayWrightFetcher:
                # Chromium runs inside its own sandbox on the stealth path and
                # off it. Scrapling asks for it only with stealth, and
                # Playwright otherwise starts Chromium with --no-sandbox.
                chromium = [
                    command for command in descendant_commands()
                    if "--type=" in command or "--remote-debugging-pipe" in command
                ]
                assert any("--type=zygote" in command for command in chromium), chromium
                unsandboxed = [command[:120] for command in chromium if "--no-sandbox" in command]
                assert not unsandboxed, unsandboxed
            assert "blocked_requests" not in first.debug
            assert second.debug["blocked_requests"] == [
                {"kind": "request", "url": "http://127.0.0.1:8080/private"},
            ]
            assert all(b is first_budget for url, b in budgets_seen if url.endswith("/first"))
            assert all(b is second_budget for url, b in budgets_seen if url.endswith(("/second", "/private")))
            other_response, _ = await browser_debug.fetch_browser_response(
                session,
                OTHER + "/other",
                target,
                target.fetcher,
                browser_debug.browser_fetch_kwargs(target, target.fetcher, proxy_url=None),
                None,
                budget=budget(),
            )
            assert other_response.css("h1::text").get() == "empty"
            headers = {name.lower(): value for name, value in page_requests()[-1][1].items()}
            assert "x-test-secret" not in headers
            assert "cookie" not in headers
            assert all(path != "/private" for path, _ in Fixture.requests)
            assert any(headers.get("Cookie") == "gate=present" for path, headers in Fixture.requests if path == "/second")

            # A disconnected browser consumes retry policy, then rebuilds state.
            await browser.close()
            recovered = await fetch(ORIGIN + "/recovered", budget())
            assert single_title(recovered) == "empty", recovered
            assert session._context is not context
            await session.aclose()
            session = BrowserSession(fetcher)
            pool.session = session
            clean = await fetch(ORIGIN + "/clean", budget())
            assert single_title(clean) == "empty", clean
            assert "Cookie" not in page_requests()[-1][1]

            # Deadline and cancellation must close the existing browser before returning.
            for ending in ("budget", "cancel"):
                await fetch(ORIGIN + "/first", budget())
                owned_browser = session._context.browser
                entered = asyncio.Event()

                async def blocked_action(*_args, entered=entered, **_kwargs):
                    entered.set()
                    await asyncio.Event().wait()

                run_budget = budget(duration=2 if ending == "budget" else 30)
                with patch.object(browser_debug, "capture_browser_state", blocked_action):
                    task = asyncio.create_task(fetch(ORIGIN + "/wait", run_budget))
                    await asyncio.wait_for(entered.wait(), 10)
                    if ending == "cancel":
                        task.cancel()
                        expected = asyncio.CancelledError
                    else:
                        expected = BudgetExceeded
                    try:
                        await task
                        raise AssertionError("fetch did not stop")
                    except expected:
                        pass
                assert not owned_browser.is_connected()
                assert session._context is None

            # Interrupt startup after launch, before the adapter receives the
            # browser/context. The registered manager must still stop the driver.
            if stealth:
                from rebrowser_playwright.async_api import BrowserType
            else:
                from playwright.async_api import BrowserType
            launch = BrowserType.launch
            started = asyncio.Event()
            launched = []

            async def interrupted_launch(*args, **kwargs):
                launched.append(await launch(*args, **kwargs))
                started.set()
                await asyncio.Event().wait()

            with patch.object(BrowserType, "launch", interrupted_launch):
                task = asyncio.create_task(fetch(ORIGIN + "/first", budget()))
                await asyncio.wait_for(started.wait(), 15)
                task.cancel()
                try:
                    await task
                    raise AssertionError("startup did not stop")
                except asyncio.CancelledError:
                    pass
            # is_connected() can retain its last value when driver shutdown
            # precedes the browser's close event. Verify the actual driver exit.
            driver = launched[0]._impl_obj._connection._transport._proc
            assert driver.returncode is not None
            assert session._context is None

            # Fail during a live fetch, while redirect capacity is reserved.
            # Cleanup must retain the failure, refund unused slots and stop the
            # driver even when page/context RPCs reject a crashed renderer.
            for ending in ("disconnect", "budget_disconnect", "crash"):
                if ending == "crash" and fetcher is not PlayWrightFetcher:
                    continue  # Page.crash is a Chromium CDP operation.
                run_budget = budget()
                Fixture.requests.clear()
                drivers = []
                failure = BudgetExceeded(BudgetLimitName.fetched_bytes, 1, 2)

                async def fail_action(page, ending=ending, drivers=drivers, failure=failure):
                    owned = page.context.browser
                    drivers.append(owned._impl_obj._connection._transport._proc)
                    if ending == "crash":
                        crashed = asyncio.Event()
                        page.on("crash", lambda _: crashed.set())
                        cdp = await page.context.new_cdp_session(page)
                        crash = asyncio.create_task(cdp.send("Page.crash"))
                        try:
                            # Reported at once only while the renderer cannot
                            # dump core: a runner pipes dumps to
                            # systemd-coredump, which held this for 219 s.
                            await asyncio.wait_for(crashed.wait(), 10)
                        finally:
                            crash.cancel()
                            with suppress(Exception, asyncio.CancelledError):
                                await crash
                    else:
                        await owned.close()
                    if ending == "disconnect":
                        raise RuntimeError("Disconnected during fetch")
                    raise failure

                try:
                    await session.fetch(
                        ORIGIN + "/failure", {"headless": True, "page_action": fail_action,
                            **({"stealth": stealth} if fetcher is PlayWrightFetcher else {})},
                        browser_debug.RouteGuard(budget=run_budget), budget=run_budget,
                    )
                    raise AssertionError("failed browser returned content")
                except (BudgetExceeded, httpx.NetworkError) as exc:
                    if ending != "disconnect":
                        assert exc is failure
                finally:
                    await session.aclose()
                # Chromium can ask for /favicon.ico just as the browser closes
                # under it. That request never reaches the route guard, so it
                # is not counted, and it is not what this checks.
                sent = run_budget.snapshot()["traffic"]["resource_types"]
                assert sent["document"]["requests"] == len(page_requests()) == 1
                # Unused redirect capacity was refunded: only the page, and a
                # favicon if the guard did release one, stay counted.
                assert run_budget.requests <= 2
                assert drivers[0].returncode is not None
    finally:
        await session.aclose()


MODE_TIMEOUT_SECONDS = 180


def _await_chain(awaited):
    """Yield each suspended frame from a task's coroutine down to what it awaits.

    Task.print_stack stops at the outermost coroutine.
    """
    while awaited is not None:
        frame = next(
            (f for f in (getattr(awaited, name, None) for name in ("cr_frame", "gi_frame", "ag_frame")) if f),
            None,
        )
        if frame is None:
            yield repr(awaited)[:300]
            return
        yield f"{frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}"
        awaited = next(
            (a for a in (getattr(awaited, name, None) for name in ("cr_await", "gi_yieldfrom", "ag_await")) if a),
            None,
        )


async def verify_within_timeout(fetcher, fetcher_type, data_dir, *, stealth):
    """Run one mode, or say where it is stuck and stop the process.

    Every step waits on a browser or a driver. One that never answers would
    otherwise hold the lane until the CI job is killed, with nothing in the log.
    """
    task = asyncio.create_task(verify(fetcher, fetcher_type, data_dir, stealth=stealth))
    done, _ = await asyncio.wait({task}, timeout=MODE_TIMEOUT_SECONDS)
    if done:
        task.result()
        return
    print(
        f"fetch-session checks for {fetcher_type} stealth={stealth} did not finish "
        f"within {MODE_TIMEOUT_SECONDS}s; pending tasks:",
        file=sys.stderr,
    )
    for pending in asyncio.all_tasks():
        if pending is not asyncio.current_task():
            print(f"  {pending.get_name()}:", file=sys.stderr)
            for where in _await_chain(pending.get_coro()):
                print(f"    {where}", file=sys.stderr)
    sys.stderr.flush()
    # Cleanup would wait on the same browser, so leave without it.
    os._exit(3)


async def main():
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with TemporaryDirectory() as data_dir:
            for fetcher, name, stealth in (
                (PlayWrightFetcher, "dynamic", False),
                (PlayWrightFetcher, "dynamic", True),
                (StealthyFetcher, "stealthy", False),
            ):
                await verify_within_timeout(fetcher, name, data_dir, stealth=stealth)
                print(json.dumps({"fetcher": name, "stealth": stealth, "session_checks": "passed"}), flush=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    asyncio.run(main())
