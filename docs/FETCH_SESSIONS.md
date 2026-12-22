# Target-scoped fetch sessions

Each `scrape_target` call owns its HTTP client or browser context through the
first page and pagination. Successful pages share cookies; browser pages also
share origin-scoped local storage. Each browser fetch creates and closes a new
page, with fresh diagnostics and route callbacks bound to that page's budget.
Targets, runs, and validation rescrapes receive separate sessions.

An unsuccessful fetch attempt discards its session before `RetryHandler` applies
the existing retry/backoff policy. Disconnected browsers are retryable transport
failures. Retries start with empty cookies and browser storage. Success, failure,
cancellation (including during startup), and budget exhaustion close owned
resources before returning and releasing the worker's browser slot. CDP cleanup
closes only the owned context and driver connection, leaving the external browser
running.

Basic HTTP retains at most one pool, keyed by logical origin, validated connection
origin, and proxy. Changing any key closes the previous pool. DNS validation,
pinned-IP/Host/SNI routing, redirect checks, byte limits, and rate limiting still
run on every request. Cookies use the logical URL's domain/path rules; HTTPX's
IP-address cookie jar never routes them. Browser headers remain scoped to the
original target origin when pagination visits another origin.

There is no process-wide pool or new service setting. Browser launch options come
from the pinned Scrapling 0.2 engines, including Chromium sandbox/stealth settings
and Camoufox options. The adapter uses their private configuration helpers; any
Scrapling upgrade must pass the real-browser smoke lane.

## Controlled benchmark, 2026-09-07

Compared baseline `1156d39` with the change that introduced sessions: one target,
five sequential HTML pages, five verified extracted titles, exhaustive
pagination, no retries, no rate-limit delay. Each trial ran in a fresh 4 GiB
container with 1 GiB shared memory and the same read-only runtime/browser image
`sha256:3c46d275b4d21f778866d2015017f1b874060ba6346033ccc10cee697f4eb50d`.
Only the mounted application source differed. Three trials per case, with warm
host image caches. The fixture used HTTP/1.1 keep-alive with TCP_NODELAY on an
isolated public-address Docker network; no destination checks were patched.

| Fetcher | Median seconds, before → after | TCP connections, before → after | Browser launches, before → after | Median peak container MiB, before → after |
| --- | --- | --- | --- | --- |
| Basic | 0.258 → 0.184 (29% less) | 5 → 1 | 0 → 0 | 110.5 → 109.1 |
| Chromium | 2.310 → 0.719 (69% less) | 5–7 → 1 | 5 → 1 | 304.8 → 308.1 |
| Camoufox | 7.042 → 2.078 (70% less) | 5 → 1 | 5 → 1 | 423.3 → 521.5 |

Connections count accepted sockets, including browser preconnects. Launch counts
wrap the real Playwright/Rebrowser launch methods. Peak memory comes from cgroup
`memory.peak` and includes the fixture server and child browser processes.
Camoufox's retained context increased median peak memory by 23%; its highest
observed after-change peak was 552.3 MiB. Keep the existing admission/memory limits.
These results establish reduced setup cost for this controlled workload; they
do not qualify retailer throughput or the joint Eyebox operating envelope.

## Regression checks

`tests/unit/test_fetch_sessions.py` exercises real TCP reuse across pagination,
two logical hosts pinned to one IP, cookie isolation between targets, retry state
reset, response/socket closure, byte exhaustion, and repeated cancellation.
Existing streaming, redirect, rate-limit, pagination, and budget checks still run.

`tests/smoke/verify_fetch_sessions.py` runs in the container/browser smoke lane for
Chromium, stealth Chromium, and Camoufox. It checks cookie/local-storage reuse,
cross-origin and cross-target isolation, fresh per-page budget/diagnostic binding,
private subrequest rejection, disconnected-browser retries, and cleanup during
page actions and browser startup. The lane also retains its existing real
browser actions, screenshots, redirects, egress checks, and graceful shutdown.
