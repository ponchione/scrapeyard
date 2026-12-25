# Scrapeyard

Scrapeyard is a config-driven web scraping service built with FastAPI,
Scrapling, Redis workers, APScheduler, SQLite, and local result artifacts.

It is useful when you want a small service around scraping jobs instead of a
collection of one-off scripts. Clients submit YAML, Scrapeyard validates it,
queues the work, runs it through the worker path, stores results, and exposes
job state over HTTP.

## Features

- Declarative YAML scrape configs
- Ad hoc and cron-scheduled jobs
- Sync, async, and auto response modes
- One queued execution path for all scrapes
- Multi-target jobs with concurrency and rate-limit controls
- Scrapling `basic`, `stealthy`, and `dynamic` fetchers
- Item-scoped extraction, typed pagination, selector transforms, and validation rules
- Browser actions for consent clicks, waits, scrolling, and load-more buttons
- JSON result artifacts stored on disk and indexed in SQLite
- Job, run, error, result, and health APIs
- Durable webhook outbox with retry
- Docker Compose setup with Redis

## Repository Layout

```text
src/scrapeyard/
  api/          FastAPI routes, middleware, serializers, dependencies
  common/       Settings, logging, IDs, time helpers
  config/       YAML loading, schema, transforms
  engine/       Scrapling integration, selectors, resilience
  models/       Shared domain models
  queue/        Redis enqueueing, worker pool, task execution
  runtime/      Health probes
  scheduler/    APScheduler cron integration
  storage/      SQLite stores and filesystem persistence
  webhook/      Outbound webhook delivery

sql/            SQLite schema scripts
tests/          Unit, integration, and live Redis tests
examples/       Example scrape configs
```

## Requirements

- Python 3.12+
- Poetry
- Redis for real app runs
- Docker and Docker Compose for the bundled local stack

## Quick Start

Install dependencies:

```bash
poetry install
```

For browser runs outside Docker, use a security-fixed Node 24.22.1 or later
in the 24.x line. Both Python browser drivers still bundle older Node builds.
Keep this override in the environment that starts Scrapeyard, including after
`poetry install` or a driver reinstall:

```bash
export PLAYWRIGHT_NODEJS_PATH="$(command -v node)"
"$PLAYWRIGHT_NODEJS_PATH" --version
poetry run python -m playwright install --no-shell chromium
poetry run python -m rebrowser_playwright install --no-shell chromium
poetry run python -m camoufox fetch
```

Check the Node version before installing or starting a browser. The Docker
image installs its own fixed Node and replaces both bundled executables.

Run Redis locally or point `SCRAPEYARD_REDIS_DSN` at an existing Redis
instance. For local runs outside Docker, override the default `/data/...` paths
to writable directories:

```bash
export SCRAPEYARD_API_KEY="$(openssl rand -hex 32)"
printf -v SCRAPEYARD_API_CREDENTIALS \
  '{"local-admin":{"identity":"local-admin","secret":"%s","scopes":["submit","read","schedule-admin","delete","health-detail","transport-admin"]}}' \
  "$SCRAPEYARD_API_KEY"
export SCRAPEYARD_API_CREDENTIALS
export SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID=local-v1
export SCRAPEYARD_ENCRYPTION_KEYS="{\"local-v1\":\"$(openssl rand -base64 32 | tr -d '\n')\"}"
export SCRAPEYARD_DB_DIR=/tmp/scrapeyard/db
export SCRAPEYARD_STORAGE_RESULTS_DIR=/tmp/scrapeyard/results
export SCRAPEYARD_ADAPTIVE_DIR=/tmp/scrapeyard/adaptive
export SCRAPEYARD_LOG_DIR=/tmp/scrapeyard/logs
poetry run uvicorn scrapeyard.main:app --host 0.0.0.0 --port 8420 --timeout-graceful-shutdown 5 --http h11 --h11-max-incomplete-event-size 32768 --workers 1
```

Check health:

```bash
curl -s http://127.0.0.1:8420/health
```

## Docker

Start the full local stack:

```bash
export SCRAPEYARD_API_KEY="$(openssl rand -hex 32)"
printf -v SCRAPEYARD_API_CREDENTIALS \
  '{"local-admin":{"identity":"local-admin","secret":"%s","scopes":["submit","read","schedule-admin","delete","health-detail","transport-admin"]}}' \
  "$SCRAPEYARD_API_KEY"
export SCRAPEYARD_API_CREDENTIALS
export SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID=local-v1
export SCRAPEYARD_ENCRYPTION_KEYS="{\"local-v1\":\"$(openssl rand -base64 32 | tr -d '\n')\"}"
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

Stop it:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml down
```

The Compose setup starts Scrapeyard and Redis, mounts persistent data at
`/data`, and expects `SCRAPEYARD_API_CREDENTIALS` from the shell or a local `.env`
file.

The production base Compose file exposes no host port. The explicit local
override publishes `127.0.0.1:8420` by default. Set
`SCRAPEYARD_BIND_ADDRESS=0.0.0.0` only on a trusted, firewalled development
host when peer containers must use the host gateway; a shared private Docker
network is preferred. The local override explicitly selects trusted-input mode
and disables the production egress-policy attestation.

For a deployment that accepts untrusted scrape YAML, configure an operator
proxy that rejects private, link-local, and metadata targets, then use the
root deployment transaction instead of calling `docker compose up` directly:

```bash
export SCRAPEYARD_PROXY_URL=https://scrape-proxy.example:8443
export SCRAPEYARD_EGRESS_ALLOW_CIDRS=203.0.113.10/32  # proxy address, if needed
sudo --preserve-env=SCRAPEYARD_PROXY_URL,SCRAPEYARD_EGRESS_ALLOW_CIDRS,SCRAPEYARD_API_CREDENTIALS,SCRAPEYARD_ENCRYPTION_KEYS,SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID \
  security/deploy-secure-compose.sh
```

The production defaults require that proxy and a connected-IP policy probe.
Startup fails if the proxy is empty/`direct`, if the controlled helper's
liveness protocol is unavailable before or after the policy challenge, or if
the private challenge port is reachable. See
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#egress) for the full host-policy and
decommissioning procedure.

Load the repository's restrictive Chromium AppArmor profile once per host
before starting Compose (and remove it during decommissioning):

```bash
sudo security/install-chromium-apparmor-profile.sh install
```

When browser-runtime dependencies change, rebuild the app container:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml \
  up -d --build --force-recreate scrapeyard
```

The image installs Playwright Chromium for standard `fetcher: dynamic` jobs,
rebrowser Chromium for `fetcher: dynamic` with `browser.stealth: true`, and
Camoufox assets for `fetcher: stealthy`. Browser versions, revisions, base
images, and the Camoufox archive checksum are pinned. The image starts directly
as the non-root UID/GID 10001 with a Chromium-specific seccomp/AppArmor policy
and no-new-privileges. Chromium uses unprivileged user namespaces; there is no
setuid helper or startup root repair. The root filesystem is read-only, the
process has no effective capabilities, and only `SYS_CHROOT` remains in the
bounding set, which keeps the seccomp filter's `chroot` rule for the
browsers' namespace sandboxes. Only `/data` plus bounded tmpfs
mounts are writable. Existing volumes need the one-time ownership migration in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## API

The typed v1 response/error contract, result compatibility mode, versioning
policy, and pagination headers are documented in
[docs/API.md](docs/API.md). Every response advertises
`X-Scrapeyard-API-Version: 1`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health`, `/health/live` | Minimal public process liveness |
| `GET` | `/health/ready` | Protected dependency/capacity readiness |
| `GET` | `/metrics` | Protected Prometheus operational metrics |
| `POST` | `/scrape` | Submit an ad hoc scrape |
| `POST` | `/jobs` | Register a scheduled job |
| `PUT` | `/jobs/{job_id}` | Replace future-run config and schedule |
| `GET` | `/jobs` | List jobs |
| `GET` | `/jobs/{job_id}` | Read job details and run state |
| `POST` | `/jobs/{job_id}/pause` | Pause future cron fires |
| `POST` | `/jobs/{job_id}/resume` | Resume future cron fires |
| `POST` | `/jobs/{job_id}/trigger` | Queue a manual run using the current config version |
| `POST` | `/jobs/{job_id}/cancel` | Cancel the current queued/running delivery and wait for quiescence |
| `DELETE` | `/jobs/{job_id}` | Delete a job |
| `GET` | `/results/{job_id}` | Read stored results |
| `GET` | `/errors` | Query stored errors |

Protected endpoints require `X-API-Key` when `SCRAPEYARD_API_CREDENTIALS` is
set. Named credentials declare `submit`, `read`, `schedule-admin`, `delete`,
`health-detail`, and/or `transport-admin` scopes and may be restricted to
project names. Reserve `transport-admin` for operators: in untrusted-submission
mode it permits caller-selected proxy and CDP transports.
`POST /scrape` accepts an optional `Idempotency-Key` containing 1–128 visible
ASCII bytes. For 24 hours by default, retrying byte-identical YAML with the
same authenticated caller and key returns the original `job_id` and `run_id`
without another enqueue. Async submissions and sync requests that are still
active return `202`; a completed sync submission returns `200`. Replays include
`Idempotency-Replayed: true`. Reusing a live key with different YAML returns
`409`. When authentication is disabled, all requests share one explicit
`local-development` idempotency scope, so keys must be unique across all local
clients. Omit the header to retain the original create-on-every-request
behavior. Only SHA-256 key/API-key digests are persisted; plaintext keys are
not logged.

Cancellation and deletion are separate, idempotent state transitions. Active
jobs must be cancelled before deletion; preserved results remain readable after
the job/YAML is removed. See
[docs/JOB_LIFECYCLE.md](docs/JOB_LIFECYCLE.md) for exact response codes, Redis
failure behavior, retention policy, and crash-retry boundaries.

### Queue priority

`execution.priority` is real queue ordering, not a timing hint. With the
default `SCRAPEYARD_QUEUE_NAME=scrapeyard`, accepted deliveries wait in
`scrapeyard:priority:high`, `scrapeyard:priority:normal`, or
`scrapeyard:priority:low`. One embedded arq Worker executes admitted work from
the existing `scrapeyard` queue, so `SCRAPEYARD_WORKERS_MAX_CONCURRENT` remains
a global handler limit and browser permits remain process-wide.

Admission is work-conserving weighted round robin with the repeating fair-turn
cycle `high, high, high, high, normal, normal, low`. The current fair turn is
preferred; when it is empty, the highest non-empty priority runs. With all
three queues continuously backlogged, normal receives two of every seven
admissions and low receives one. A waiting lower-priority delivery is selected
within at most seven further admission decisions (at most six other starts),
after work already admitted or running. There is no wall-clock bound because
running jobs are never preempted. Deliveries are FIFO within one priority.

Ad-hoc, scheduled, and startup-recovered deliveries all use this routing. The
first enqueue of a `run_id` wins across all queues; a duplicate cannot change
its priority or create another executable delivery. `/health/ready` reports
`workers.queue_depths` for the three priority intake queues. These counts
include waiting and deferred sorted-set members, but exclude work already
admitted to the base queue and work in progress.

## Example Config

```yaml
project: demo
name: example-job

target:
  url: https://example.com
  fetcher: basic
  selectors:
    title: h1
```

Submit it:

```bash
curl -sS \
  -H "X-API-Key: $SCRAPEYARD_API_KEY" \
  -H "Idempotency-Key: $(openssl rand -hex 16)" \
  -H "Content-Type: application/x-yaml" \
  --data-binary @examples/basic-scrape.yaml \
  http://127.0.0.1:8420/scrape
```

More examples:

- [examples/basic-scrape.yaml](examples/basic-scrape.yaml)
- [examples/dynamic-product-grid.yaml](examples/dynamic-product-grid.yaml)
- [examples/dynamic-consent-scroll.yaml](examples/dynamic-consent-scroll.yaml)
- [examples/load-more-product-grid.yaml](examples/load-more-product-grid.yaml)
- [examples/scheduled-product-monitor.yaml](examples/scheduled-product-monitor.yaml)
- [template.yaml](template.yaml)

## Configuration Notes

Exactly one of `target` or `targets` is required.

Per-domain rate limits, circuit breakers, artifact directories, and result
source labels share one canonical URL identity. Hostnames are lowercased and
IDNA-encoded, trailing dots and explicit default HTTP/HTTPS ports are removed,
and non-default ports remain separate origins.

A non-ASCII hostname is accepted only when IDNA 2003 and strict IDNA 2008
encode it to the same name; otherwise it is rejected as an unsafe URL, because
the URL guard and the client would disagree about which site it names.
`straße.example` is rejected: it is `strasse.example` under IDNA 2003 and
`xn--strae-oqa.example` under IDNA 2008. So are names IDNA 2008 does not
allow, such as `☃.example` or one spelled with fullwidth letters. Write such a
host in its ASCII `xn--` form. Names like `bücher.example` are accepted as
before. An ASCII hostname containing `<`, `>` or `^` is rejected too.

Configuration YAML rejects aliases, duplicate keys, and collection nesting
beyond 50 levels. Excessive nesting is reported as a sanitized HTTP 422 rather
than an internal parser error.

Common target fields:

| Field | Purpose |
| --- | --- |
| `url` | Target URL |
| `fetcher` | `basic`, `stealthy`, or `dynamic` |
| `selectors` | Output fields mapped to CSS or XPath selectors |
| `item_selector` | Optional repeated-item container selector |
| `pagination` | Optional next-page selector or page parameter, pagination mode, and total page limit (`max_pages` is at least 1) |
| `browser` | Optional browser runtime controls and pre-extraction actions for `dynamic` or `stealthy` fetches; rejected for `basic` |
| `proxy` | Optional per-target proxy override; `{session}` in the credentials becomes one random token per run |
| `map_detection` | Optional pricing visibility detection rules |
| `stock_detection` | Optional stock status detection rules |

`execution.fail_strategy: all_or_nothing` publishes records only when every
target succeeds. If any target fails, both grouping modes persist an empty
`results` value and all database/webhook record counts are zero; redacted
per-target diagnostics remain available under `targets`.

Selector transforms can be chained with `|`. Supported string transforms are
`trim`, `collapse_whitespace`, `lowercase`, `uppercase`, `prepend`, `append`,
`replace`, `remove`, `strip_prefix`, `strip_suffix`, `regex`, `extract`, and
`default`.

Each target accepts at most 100 selectors. Selector field names are limited to
256 characters and CSS/XPath queries to 4,096 characters. The historical
`SCRAPEYARD_TRANSFORM_MAX_VALUE_BYTES` setting applies to every extracted
selector value, including selectors without transforms. Values are measured as
UTF-8 bytes. During extraction, the run also reserves the compact JSON size of
each result value against `SCRAPEYARD_RUN_MAX_SERIALIZED_RESULT_BYTES`; an exact
check of the complete artifact remains in place before it is written.

MAP and per-status stock detection accept at most 100 text patterns and 50 CSS
selectors per list. Text/price patterns are limited to 512 characters;
detection CSS uses the normal 4,096-character selector limit. Blank text/CSS
patterns and duplicates are rejected, while an explicitly empty MAP
`price_value_patterns` entry remains supported for sites that emit an empty raw
price. Validation accepts at most 100 unique, nonblank `required_fields`.
Extraction/detection and validation run outside the event loop under the one
run deadline, with deadline checkpoints inside record/pattern loops.

Example transform chain:

```yaml
selectors:
  title:
    query: ".product-title::text"
    transform: "trim|collapse_whitespace"
  price:
    query: ".price::text"
    transform: 'trim|strip_prefix("$")|remove(",")'
```

Pagination accepts the same short-form CSS selector style as selectors, or a
long-form selector when XPath is needed:

```yaml
pagination:
  next:
    query: "//a[contains(., 'Next')]"
    type: xpath
  max_pages: 5
```

When the next control has no usable link but pages are addressable by a query
parameter, set `page_param`. Page *k* is the first page's final URL with that
parameter set to `page_first + (k - 1) * page_step` (defaults 1 and 1); other
query parameters are kept as they are. Use `page_first: 0` and `page_step: 24`
for offset-style listings. A configured `next` selector then only signals that
another page exists; its absence stops with `exhausted`. Page-parameter
pagination also stops with `exhausted` when a page extracts no records, and
with `repeated_page` when a page returns exactly the records of an earlier page.

```yaml
pagination:
  page_param: page
  next: "button.pagination-next:not([disabled])"
  max_pages: 20
```

Client-rendered listings that change pages only in the browser can use
`mode: click` with `dynamic` or `stealthy` fetchers. After the first page is
captured, Scrapeyard clicks the first visible, enabled `next` element in the
live page, waits until the `item_selector` matches (or, without one, the page
body) change, applies `browser.wait_for_selector`/`wait_ms` again, and extracts
each rendered page like a fetched page. After a click, a `wait_ms` above 250
ends early once the page has made no DOM change for 250 ms with no request in
flight (images, fonts and stylesheets aside), so a page still loading or
rendering content keeps waiting, up to the full `wait_ms`. It stops at
`max_pages`, with
`exhausted` when the control is missing, hidden, disabled or `aria-disabled`,
with `repeated_page` when a click leaves the items unchanged or returns an
earlier page, and with `unknown` when a click fails. Each snapshot counts
against the fetched-byte budget; requests triggered by clicks pass through the
same browser guards and request budget.

```yaml
pagination:
  mode: click
  next: "nav[aria-label='pagination'] a[aria-label='Next page']"
  max_pages: 10
```

Rotating proxy gateways usually pick a sticky exit IP from a session name in the
proxy credentials. Put `{session}` in the proxy username or password (for
example `http://customer-session-{session}:secret@gate.example.test:7000`) and
each run substitutes one random 16-character hex token: every target and page
in that run shares the exit session, and the next run gets a new one. The
placeholder is rejected outside the credentials, and logs report only the proxy
host and port.

Browser targets load many subrequests the extraction never needs: scripts, XHR
and beacons, often from third-party hosts. Each one costs proxy bytes and is
another chance to trip bot defenses. `run_budget.traffic` shows where a run's
requests go; three opt-in `browser` options abort requests before they are sent:

| Option | Effect |
| --- | --- |
| `block_third_party` | Abort subrequests to hosts outside the target URL's registrable domain (`www.example.test` and `img.example.test` share `example.test`). Default `false`. |
| `third_party_allow_hosts` | Hosts still requested with `block_third_party`, such as a CDN that serves product HTML or data. An entry also allows its subdomains. Requires `block_third_party: true`. |
| `block_url_patterns` | Abort subrequests whose full URL, query string included, matches a pattern. Only `*` is a wildcard (any characters); everything else is literal. Applies to first-party and allowed hosts too. |

Top-level page navigations (the target, its redirects, pagination and clicked
pages) are never blocked. Blocked requests are counted as `blocked` for their
host in `run_budget.traffic`. Start with `block_third_party: true`, compare the
extracted records with an unblocked run, and allow-list the hosts the page
needs if items go missing:

```yaml
browser:
  block_third_party: true
  third_party_allow_hosts: [static.example-cdn.test]
  block_url_patterns: ["*/api/beacon?*", "*/collect?*"]
```

Browser-backed targets may define an ordered `browser.actions` list with
`click`, `wait_for_selector`, `wait_ms`, `scroll`, and `repeat_click` actions.
Use hard limits such as `times` or `max_times` on repeating actions.
Each action rejects fields it does not use: `times` and `pixels` belong to
`scroll`, `max_times` belongs to `repeat_click`, and the post-click
`wait_for_selector` is accepted by `click` and `repeat_click`. Numeric controls
must be YAML numbers rather than booleans.
For `fetcher: stealthy`, `browser.additional_arguments` deliberately accepts
only YAML-safe Camoufox overrides: `locale` (one tag or a list), `fonts` (a
bounded list of names), `custom_fonts_only` (which requires `fonts`), and
`window` (a two-integer `[width, height]` list). Python-object controls such as
custom fingerprints and screen constraint objects are not accepted by the
service schema.
`browser.humanize` accepts literal `true`/`false` or a positive, finite maximum
cursor-movement duration no greater than 60 seconds.

Example browser actions:

```yaml
browser:
  actions:
    - type: click
      selector: "#accept-cookies"
      optional: true
      timeout_ms: 3000
      wait_ms: 500
    - type: wait_for_selector
      selector: ".product-card"
      timeout_ms: 15000
    - type: scroll
      times: 3
      pixels: 1000
      wait_ms: 500
    - type: repeat_click
      selector: "button.load-more"
      max_times: 8
      wait_for_selector: ".product-card"
      wait_ms: 750
      optional: true
```

Common job fields:

| Field | Purpose |
| --- | --- |
| `project` | Project namespace |
| `name` | Job name |
| `targets` | Multi-target scrape definition |
| `schedule` | Cron schedule for `POST /jobs` |
| `execution` | Mode, priority, concurrency, delay, and fail strategy |
| `retry` | Retry policy |
| `validation` | Required fields, minimum result count, empty-result action |
| `output` | Result grouping |
| `webhook` | Completion notification target |

`execution.domain_rate_limit` is the minimum interval between top-level
fetch/navigation attempts to the same canonical host. It applies to initial
fetches, retries, redirect hops, pagination, and validation retries. Browser
subresources are not throttled by this setting.

`execution.post_target_delay` adds a gap after a target finishes and before the
next target starts. It requires `concurrency: 1`, defaults to zero, and uses the
remaining run deadline. No gap follows the last target or an open domain circuit.

`execution.domain_daily_page_limit` caps top-level page attempts per host per
UTC day, shared across runs and workers (through Redis when shared domain pacing
is enabled). Every initial fetch, retry, pagination page, and click-pagination
page counts before it is sent; browser subresources do not. A job value can only
lower a nonzero `SCRAPEYARD_DOMAIN_DAILY_PAGE_LIMIT` and applies alone when the
service limit is `0`. An exhausted budget stops the target without a request
(`domain_daily_limit`, not retried); pages already extracted are kept with the
`domain_guard` stop reason. When a target is classified as an access denial
(blocked response, challenge, consent or login gate, HTTP 401/403), the host
cools down for `SCRAPEYARD_DOMAIN_DENIAL_COOLDOWN_SECONDS`; later targets and
runs on that host fail fast with `domain_cooldown` and make no request. Each
run reports these outcomes in `run_budget.domain_guard`. Operators inspect or
clear a host with `GET`/`DELETE /domains/{host}/guard`.

`execution.reuse_browser: true` keeps one browser and context for the run's
browser targets that share a registrable domain, fetcher, proxy and `browser`
block, instead of launching a browser per target. Each fetch still opens a fresh
page, and routes, budgets, URL guards and per-target diagnostics are unchanged.
Cookies, local storage and other context state carry over from one target to the
next, so a consent or session cookie one target receives is sent by the next.
With `concurrency` above 1, a group keeps up to `concurrency` browsers and each
running target uses one of them alone; the run never holds more than
`concurrency` browsers, closing an idle browser of another group before opening
one. Between targets an idle shared browser stays open: it holds no
`SCRAPEYARD_WORKERS_MAX_BROWSERS` slot but its memory counts in the memory
headroom check. A shared browser is replaced by a fresh one (new context, no
cookies) once it has handled 250 requests (sent, blocked or cached), because the
Playwright driver's heap grows while one browser lives long; on pages with
hundreds of requests that means one browser per target again. All of the run's
browsers close when its targets finish. Default `false`.

Playwright turns the browser's HTTP cache off while requests are routed, and
Scrapeyard routes every browser request through its URL guard, so without this
option every page downloads its scripts again. With `reuse_browser`, the run
also keeps a script cache: a script or stylesheet response that a private HTTP
cache could reuse (`GET`, status 200, a positive `max-age` or `Expires`, no
`no-store`, `no-cache`, `private` or `Set-Cookie`, `Vary` at most
`Accept-Encoding`) is stored once, and later requests for the same URL from the
same site's targets are answered from memory while fresh. The request still
passes every guard and block rule first; it is counted as `cached` in
`run_budget.traffic` instead of as a request, and it uses no request budget. The
cache holds up to 32 MiB per run, URLs and headers included (8 MiB per response
body), outlives replaced browsers and is dropped when the run's targets finish. Cached bodies reach the
browser through the Playwright driver, which adds roughly 20 MB to its peak
memory per running browser.

`execution.page_cache` is a development aid for iterating on selectors without
contacting the site. `record` stores the rendered HTML and minimal metadata of
every successful top-level page (initial, pagination, and click-pagination
snapshots) under `SCRAPEYARD_PAGE_CACHE_DIR`, keyed by canonical URL and
fetcher. `replay` serves those pages with no network access and no browser
launch; extraction and pagination run unchanged, and a page that was never
recorded fails the target (or stops pagination) with `cache_miss`. Results
carry a top-level `page_cache` field and, in replay, each target's
`recorded_at`. Replayed output is not a live observation of the site. Jobs that
set `record` or `replay` are rejected when the service has no cache directory.
A page `record` cannot write (the directory is full, read-only or not the
service's), or does not write because something it would write holds a resolved
`SCRAPEYARD_SECRET_*` value, is still returned; its `debug.page_cache` says
`"stored": false`. Recorded URLs keep no userinfo.

`retry.max_attempts` is the total number of attempts per request, including the
initial attempt. HTTP 401, 403 and 407 stop immediately even when listed as
retryable. A target that ends on a retryable status reports that last
response's status, title and excerpt in `debug`, as any other HTTP failure
does, and a challenge served as 401, 403 or 429 is reported as
`challenge_page`. Connection and timeout failures follow the same backoff,
cancellation, rate-limit, metric, and run-budget policy as retryable HTTP statuses.

Terminal webhook intent is durable before a run is reported complete. Each
logical event uses a stable `whv1_<sha256>` delivery ID derived only from its
job ID, run ID, and event, and the same ID is sent to the receiver for
deduplication. HTTP delivery remains asynchronous and at-least-once; startup
repairs a missing terminal intent and replays pending rows without resetting
already delivered or permanently failed deliveries. See
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the transaction and cross-database
consistency boundaries.

The six-hour cleanup cycle applies normal result retention first, then validates
metadata-backed artifacts and reconciles stale filesystem orphans and known
atomic-write temporary files. Reconciliation is dry-run by default. A
metadata row remains authoritative even after its parent job is deleted with
`delete_results=false`; missing, unsafe, unreadable, or corrupt `results.json`
files are reported as storage failures and are not repaired or deleted. See
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#result-artifact-reconciliation) before
enabling destructive reconciliation.

Repeated full retention and artifact-reconciliation cursor pages drain within
per-category item and shared-time budgets. Metadata and filesystem scans report
exhaustion independently, persist their keyset cursors across restarts, and a
saturated cycle resumes after a short catch-up delay rather than the normal
interval. The same cycle bounds operational history. Old terminal ad-hoc jobs are removed
through resumable deletion while their result metadata/artifacts follow the
separate result policy. Scheduled run rows, their reconciled webhook
tombstones, and error rows are pruned in bounded batches. API `run_count` and
`last_run_at` are lifetime summaries and do not shrink when detailed run
history is compacted.

## Settings

All service settings use the `SCRAPEYARD_` prefix and are listed below with
their code defaults.

The base Compose deployment passes every runtime setting through from the shell
or `.env` while retaining its checked-in default. The three
`SCRAPEYARD_QUALIFICATION_*` settings are intentionally unavailable there; they
are reserved for the destructive, local-only release-qualification Compose
profile.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SCRAPEYARD_API_CREDENTIALS` | empty | Named JSON credentials with identity, secret, scopes, and optional projects. Unset, with no legacy keys, leaves the API open for local development; set, it must name at least one credential |
| `SCRAPEYARD_API_KEYS` | empty | Deprecated full-admin migration allow-list; remove after converting to named credentials |
| `SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST` | empty | JSON map of project names to permitted `SCRAPEYARD_SECRET_*` references; `*` defines explicitly shared names |
| `SCRAPEYARD_ENCRYPTION_KEYS` | empty | Required JSON key-ID to base64 32-byte AES key map for persisted secrets; startup fails while empty |
| `SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID` | empty | Required key ID used for new writes and startup rotation |
| `SCRAPEYARD_HEALTH_PROBE_TIMEOUT_SECONDS` | `2` | Per-operation timeout for detailed readiness probes and metric snapshots |
| `SCRAPEYARD_HEALTH_DISK_FREE_MIN_MB` | `100` | Minimum free MiB on the result storage volume; readiness fails below it |
| `SCRAPEYARD_HEALTH_INCLUDE_PROJECTS` | `false` | Include per-project job counts in `/health/ready` |
| `SCRAPEYARD_UNTRUSTED_SUBMISSIONS` | `false` (`true` in production Compose) | Require the operator proxy and policy probe; restrict submitted proxy/CDP overrides to `transport-admin` callers |
| `SCRAPEYARD_PROXY_URL` | empty | Operator-controlled default proxy; required and cannot be `direct` in untrusted-submission mode. `{session}` in the credentials becomes one random token per run |
| `SCRAPEYARD_EGRESS_POLICY_PROBE_HOST` | empty (`172.30.0.248` in production Compose) | Controlled non-public numeric address hosting the two-channel policy probe |
| `SCRAPEYARD_EGRESS_POLICY_PROBE_PORT` | `0` (`8080` in production Compose) | Challenge port that must be denied while the helper is live |
| `SCRAPEYARD_EGRESS_POLICY_PROBE_LIVENESS_PORT` | `0` (`8081` in production Compose) | Narrowly allowed protocol port proving the helper and challenge listener remain live |
| `SCRAPEYARD_EGRESS_POLICY_PROBE_TIMEOUT_SECONDS` | `1` | Bounded startup attempt for the connected-IP policy probe |
| `SCRAPEYARD_METRICS_REFRESH_INTERVAL_SECONDS` | `5` | Minimum interval between durable Prometheus gauge refreshes |
| `SCRAPEYARD_REDIS_DSN` | `redis://redis:6379/0` | Redis connection for `arq` |
| `SCRAPEYARD_QUEUE_NAME` | `scrapeyard` | Base arq execution queue; priority intake queues append `:priority:high`, `:priority:normal`, and `:priority:low` |
| `SCRAPEYARD_DB_DIR` | `/data/db` | SQLite database directory |
| `SCRAPEYARD_STORAGE_RESULTS_DIR` | `/data/results` | Result artifact directory |
| `SCRAPEYARD_STORAGE_RETENTION_DAYS` | `30` | Age after which stored result artifacts become eligible for deletion |
| `SCRAPEYARD_STORAGE_MAX_RESULTS_PER_JOB` | `100` | Newest result artifacts kept per job |
| `SCRAPEYARD_STORAGE_CLEANUP_INTERVAL_SECONDS` | `21600` | Interval between storage cleanup and reconciliation cycles |
| `SCRAPEYARD_STORAGE_CLEANUP_BATCH_SIZE` | `500` | Maximum result metadata rows or filesystem entries processed per bounded transaction/reconciliation cursor page |
| `SCRAPEYARD_STORAGE_CLEANUP_CYCLE_MAX_ITEMS_PER_PHASE` | `10000` | Maximum eligible items drained per retention category in one maintenance cycle |
| `SCRAPEYARD_STORAGE_CLEANUP_CYCLE_MAX_SECONDS` | `60` | Shared elapsed-time ceiling for one cleanup cycle |
| `SCRAPEYARD_STORAGE_CLEANUP_CATCHUP_DELAY_SECONDS` | `5` | Delay before another cycle when a cleanup budget is saturated |
| `SCRAPEYARD_STORAGE_ORPHAN_GRACE_SECONDS` | `86400` | Minimum artifact age before orphan/temp removal eligibility |
| `SCRAPEYARD_STORAGE_RECONCILIATION_DRY_RUN` | `true` | Report eligible orphan/temp removals without changing files |
| `SCRAPEYARD_STORAGE_RECONCILIATION_MAX_ENTRIES_PER_RUN` | `10000` | Maximum filesystem entries in one run's artifact tree before reconciliation records a scan failure and leaves it untouched |
| `SCRAPEYARD_ADAPTIVE_DIR` | `/data/adaptive` | Scrapling adaptive state directory |
| `SCRAPEYARD_LOG_DIR` | `/data/logs` | Log directory |
| `SCRAPEYARD_LOG_LEVEL` | `INFO` | Python logging level name, such as `DEBUG` or `WARNING` |
| `SCRAPEYARD_SYNC_TIMEOUT_SECONDS` | `15` | Max wait for sync scrape responses |
| `SCRAPEYARD_SYNC_POLL_DELAY_SECONDS` | `0.5` | Sync response polling interval |
| `SCRAPEYARD_IDEMPOTENCY_KEY_MAX_BYTES` | `128` | Maximum visible-ASCII idempotency key length |
| `SCRAPEYARD_IDEMPOTENCY_RETENTION_HOURS` | `24` | Caller/key replay and conflict window |
| `SCRAPEYARD_IDEMPOTENCY_CLEANUP_BATCH_SIZE` | `1000` | Maximum expired key records removed per bounded cleanup transaction |
| `SCRAPEYARD_RATE_LIMIT_REQUESTS` | `600` | Maximum API requests per caller in one sliding window; `0` disables the limiter |
| `SCRAPEYARD_RATE_LIMIT_WINDOW_SECONDS` | `60` | API sliding-window length in seconds |
| `SCRAPEYARD_RATE_LIMIT_MAX_KEYS` | `10000` | Maximum live API-key/client-IP rate-limit buckets; new identities are refused at saturation |
| `SCRAPEYARD_ADMIN_READ_DEFAULT_LIMIT` | `100` | Page size for `GET /jobs` and `GET /errors` without a `limit` |
| `SCRAPEYARD_ADMIN_READ_MAX_LIMIT` | `500` | Largest accepted `limit` for `GET /jobs` and `GET /errors`; larger values return 400 |
| `SCRAPEYARD_DOMAIN_RATE_LIMIT_SHARED` | `true` | Use Redis for cross-job domain pacing when the queue connection is available |
| `SCRAPEYARD_DOMAIN_RATE_LIMIT_MAX_DOMAINS` | `10000` | Maximum process-local domain pacing entries when shared pacing is disabled |
| `SCRAPEYARD_DOMAIN_DAILY_PAGE_LIMIT` | `0` | Top-level page attempts per host per UTC day across all runs; `0` is unlimited (pages are still counted) |
| `SCRAPEYARD_DOMAIN_DENIAL_COOLDOWN_SECONDS` | `21600` | Cooldown after a host denies access; later targets on that host fail fast without a request; `0` disables |
| `SCRAPEYARD_PAGE_CACHE_DIR` | empty | Directory for `execution.page_cache` record/replay; empty makes the page cache unavailable |
| `SCRAPEYARD_HISTORY_ADHOC_JOB_RETENTION_DAYS` | `30` | Terminal ad-hoc job history window before resumable metadata deletion |
| `SCRAPEYARD_HISTORY_SCHEDULED_RUN_RETENTION_DAYS` | `30` | Scheduled run history age window |
| `SCRAPEYARD_HISTORY_SCHEDULED_RUN_RETENTION_COUNT` | `100` | Maximum newest scheduled runs retained per job; age expiry may retain fewer |
| `SCRAPEYARD_HISTORY_ERROR_RETENTION_DAYS` | `30` | Structured error history window |
| `SCRAPEYARD_HISTORY_WEBHOOK_TOMBSTONE_RETENTION_DAYS` | `30` | Scrubbed tombstone window before atomic run/tombstone compaction |
| `SCRAPEYARD_HISTORY_ADHOC_JOB_CLEANUP_BATCH_SIZE` | `100` | Maximum ad-hoc jobs selected per bounded cleanup transaction |
| `SCRAPEYARD_HISTORY_SCHEDULED_RUN_CLEANUP_BATCH_SIZE` | `500` | Maximum scheduled runs selected per bounded cleanup transaction |
| `SCRAPEYARD_HISTORY_ERROR_CLEANUP_BATCH_SIZE` | `1000` | Maximum error rows removed per cleanup operation |
| `SCRAPEYARD_SCHEDULER_MISFIRE_GRACE_SECONDS` | `60` | Maximum lateness for one coalesced in-process cron fire |
| `SCRAPEYARD_SCHEDULER_JITTER_MAX_SECONDS` | `120` | Maximum random delay added to each cron fire |
| `SCRAPEYARD_WORKERS_MAX_CONCURRENT` | `4` | Max concurrent jobs |
| `SCRAPEYARD_WORKERS_MAX_BROWSERS` | `2` | Max concurrent browser targets across all jobs |
| `SCRAPEYARD_WORKERS_MEMORY_LIMIT_MB` | `4096` (`3072` in production Compose) | Memory ceiling for starting jobs and browser targets; `0` disables memory admission |
| `SCRAPEYARD_WORKERS_CANCELLATION_GRACE_SECONDS` | `10` | Bounded arq abort and worker-quiescence wait when cancelling a run that has started |
| `SCRAPEYARD_WORKERS_SHUTDOWN_GRACE_SECONDS` | `30` | Shutdown grace shared by worker and webhook shutdown; running jobs drain until a quarter of it (at most 5 s) remains, then are cancelled and record their failure |
| `SCRAPEYARD_WORKERS_REDIS_CONNECT_TIMEOUT_SECONDS` | `10` | Timeout for the worker pool's Redis connection at startup |
| `SCRAPEYARD_WORKERS_QUEUED_CLAIM_TIMEOUT_SECONDS` | `300` | Age after which an unclaimed queued delivery may be replaced |
| `SCRAPEYARD_WORKERS_QUEUE_PAYLOAD_TTL_SECONDS` | `604800` | Redis payload lifetime and maximum uninterrupted priority-queue residence before repair |
| `SCRAPEYARD_WORKERS_QUEUED_RECONCILIATION_INTERVAL_SECONDS` | `60` | Interval between bounded repairs of stale accepted queue deliveries |
| `SCRAPEYARD_WORKERS_QUEUED_RECONCILIATION_BATCH_SIZE` | `100` | Maximum stale queued SQLite runs inspected per periodic repair pass |
| `SCRAPEYARD_WORKERS_RUNNING_HEARTBEAT_TIMEOUT_SECONDS` | `600` | Time since the last persisted run heartbeat before recovery is allowed |
| `SCRAPEYARD_WORKERS_RUNNING_RECONCILIATION_INTERVAL_SECONDS` | `60` | Interval between bounded stale-running and terminal-intent repair passes |
| `SCRAPEYARD_WORKERS_RUNNING_RECONCILIATION_BATCH_SIZE` | `100` | Maximum stale-running and terminal-intent rows processed per repair pass |
| `SCRAPEYARD_WORKERS_HEARTBEAT_INTERVAL_SECONDS` | `30` | Monotonic interval between persisted run heartbeats; at most one third of the running timeout |
| `SCRAPEYARD_BASIC_FETCH_TIMEOUT_SECONDS` | `30` | Basic-fetch timeout for each connect, write and read, and for each request through its last body byte |
| `SCRAPEYARD_RUN_MAX_DURATION_SECONDS` | `900` | Overall monotonic deadline for one run |
| `SCRAPEYARD_RUN_MAX_REQUESTS` | `10000` | Aggregate admitted source HTTP requests, including redirects and retries |
| `SCRAPEYARD_RUN_MAX_FETCHED_BYTES` | `104857600` | Aggregate decoded basic bodies and rendered browser UTF-8 HTML; not browser wire bytes |
| `SCRAPEYARD_RUN_MAX_EXTRACTED_RECORDS` | `100000` | Aggregate extracted records across targets, pages, and validation retries |
| `SCRAPEYARD_RUN_MAX_SERIALIZED_RESULT_BYTES` | `52428800` | Aggregate extracted JSON growth ceiling plus exact maximum UTF-8 bytes for persisted result JSON |
| `SCRAPEYARD_RUN_MAX_BROWSER_DEBUG_BYTES` | `26214400` | Aggregate browser excerpt and screenshot bytes per run |
| `SCRAPEYARD_BROWSER_DEBUG_ENABLED` | `false` | Also save full-page screenshots of captured browser pages under each run's `artifacts/` directory, within the browser-debug byte budget |
| `SCRAPEYARD_RUN_THREAD_MAX_WORKERS` | `4` | Dedicated bounded capacity for run-scoped selector, validation, and DNS thread work |
| `SCRAPEYARD_WORKERS_MAX_ACCEPTED_RUNS` | `100` | Atomic cap on queued plus running owners; overload returns 503 with Retry-After |
| `SCRAPEYARD_WORKERS_BROWSER_MEMORY_RESERVE_MB` | `512` | Additional memory headroom reserved per active browser target |
| `SCRAPEYARD_API_RESULT_THREAD_MAX_WORKERS` | `2` | Dedicated bounded capacity for loading, off-loop rendering and sending result responses; a body still unsent after 20 s stops counting against it |
| `SCRAPEYARD_TRANSFORM_REGEX_TIMEOUT_SECONDS` | `0.1` | Per-operation deadline for selector regex transforms |
| `SCRAPEYARD_TRANSFORM_REGEX_MAX_PATTERN_BYTES` | `2048` | Maximum UTF-8 size of a selector regex pattern |
| `SCRAPEYARD_TRANSFORM_MAX_PIPELINE_STEPS` | `32` | Maximum transforms in one selector pipeline |
| `SCRAPEYARD_TRANSFORM_MAX_VALUE_BYTES` | `1048576` | Historical name for the maximum UTF-8 bytes of every selector value, with or without transforms |
| `SCRAPEYARD_CIRCUIT_BREAKER_MAX_FAILURES` | `3` | Consecutive transient upstream failures before opening a domain circuit |
| `SCRAPEYARD_CIRCUIT_BREAKER_COOLDOWN_SECONDS` | `300` | Open interval before exactly one half-open probe is admitted |
| `SCRAPEYARD_CIRCUIT_BREAKER_MAX_DOMAINS` | `10000` | Maximum retained per-domain circuit states |
| `SCRAPEYARD_CIRCUIT_BREAKER_INACTIVE_TTL_SECONDS` | `3600` | Idle lifetime for sub-threshold circuit history |
| `SCRAPEYARD_WEBHOOK_MAX_DELIVERY_ATTEMPTS` | `5` | Total durable delivery attempts, including the first (at most 100) |
| `SCRAPEYARD_WEBHOOK_MAX_DELIVERY_AGE_SECONDS` | `86400` | Maximum age from durable intent creation to another attempt (at most 30 days) |
| `SCRAPEYARD_WEBHOOK_DISPATCH_CONCURRENCY` | `4` | Maximum simultaneous webhook HTTP attempts |
| `SCRAPEYARD_WEBHOOK_DISPATCH_BATCH_SIZE` | `100` | Maximum due rows loaded into one bounded dispatch batch |
| `SCRAPEYARD_WEBHOOK_DELIVERED_RETENTION_DAYS` | `7` | Full delivered-row inspection window before secret scrubbing |
| `SCRAPEYARD_WEBHOOK_FAILED_RETENTION_DAYS` | `30` | Full failed-row inspection window before secret scrubbing |
| `SCRAPEYARD_MAX_REQUEST_BYTES` | `262144` | Max request body size |
| `SCRAPEYARD_ALLOWED_HOSTS` | empty | Comma-separated host names and addresses a request's `Host` may give; any other gets `400`. Empty accepts any. When set it must include `127.0.0.1`, which the container's health check and the backup ask |
| `SCRAPEYARD_QUALIFICATION_MODE` | `false` | Local release qualification only: enables the destructive crash checkpoints |
| `SCRAPEYARD_QUALIFICATION_CRASH_POINT` | empty | Local release qualification only: the checkpoint at which the process blocks for the runner's SIGKILL; requires qualification mode |
| `SCRAPEYARD_QUALIFICATION_MARKER_DIR` | `/run/scrapeyard-qualification` | Local release qualification only: directory holding the runner-created sentinel |

Validation rules for each setting live in
[src/scrapeyard/common/settings.py](src/scrapeyard/common/settings.py).

Circuit breakers count connection/network errors, timeouts, HTTP 429, and HTTP
5xx responses. Selector, validation, budget, cancellation, local browser, and
ordinary non-retryable HTTP 4xx failures remain observable errors but do not
affect shared domain availability. After cooldown, one half-open probe is
admitted; its transient failure starts a fresh cooldown and its successful
upstream response closes the circuit.

Within one run, a denied host (including its `www` spelling and other ports)
prevents pending targets on that host from starting. Detected access interstitials
without matching content stop before pagination or validation retries. Independent
hosts still run. Targets already fetching concurrently are not cancelled; use
`concurrency: 1` when acquisition must stop at the first denial.

Run duration, request, fetched-byte, record, and serialized-result budget violations
always finish the run as `failed`, regardless of `execution.fail_strategy`.
The job, run, compact failure result, and a `budget_exceeded` error remain
queryable. Structured error details include `limit_name`, `configured_limit`,
and `observed_amount`. Exact-boundary payloads are accepted; the first
over-limit reservation stops remaining target work.

Optional `execution.max_requests`, `max_fetched_bytes`, `max_extracted_records`
and `max_serialized_result_bytes` are positive integer caps that can only shorten
the service limits. Success and failure artifacts retain effective limits and
counters in `run_budget`.

`run_budget.traffic` breaks the run's requests down by host so a config author
can see what a browser target loads and what to block: totals for first-party
hosts (the target URL's registrable domain) and third-party hosts, and the 25
hosts with the most requests, each with requests sent, requests blocked before
sending, and response bytes received (browser: headers plus encoded body; basic:
encoded body), plus requests answered from the run's script cache (`cached`).
The same counts are split by resource type (`document`, `script`, `xhr`,
`fetch`, `other`) for the run and for each listed host. Only hostnames are kept,
never paths or query strings. See
[docs/API.md](docs/API.md#traffic-by-host).

Basic fetches reserve before each redirect or retry dispatch. Browser context
routes cover documents, subresources and popups. Each admitted browser request
reserves 21 slots for the pinned native redirect ceiling; unused slots are
refunded only after pages close. A run can therefore stop conservatively with
fewer actual requests than its cap. Workers and sockets are blocked, and the
context goes offline before page cleanup, including cancellation. Before closing
pages, document policies deny new loads from unload handlers; Firefox's native
fetch-keepalive transport is disabled. Cookies and
storage survive successful page fetches within the same target. Domain metadata
uses the dependency's bundled public-suffix snapshot without runtime downloads.
Native transport retries/background traffic, event races, remote CDP and other
browser builds do not have an independently enforced all-wire request guarantee.

Basic bodies are counted while streaming, including redirects/retries. Browser
rendered HTML is measured inside the browser before transfer to Python; the HTML
of a failed fetch, whose pages are discarded, is not counted. That
limit does not bound browser network bytes, downloaded subresources or browser
memory already used. Use separate container memory/process limits; a strict wire
byte ceiling would require an independently metered transport. Browser diagnostics
have a separate budget: HTML is sliced inside the browser, excerpts are truncated
or omitted, and screenshots are omitted before writing when they do not fit.
These diagnostic omissions do not fail an otherwise successful run.

Each target's browser, context, pages and driver close when the target finishes
(with `execution.reuse_browser`, when the run's targets finish). A browser that
leaves a page read or a click-pagination check unanswered for 30 seconds is
killed, and the target's `retry` policy starts the target again in a new one.
When the last running job ends, the worker also collects garbage and, on glibc,
returns freed heap pages to the operating system (`malloc_trim`), so an idle
service drops back toward its startup memory instead of keeping the heap high
from parsing pages and building results. Objects built at startup are frozen
out of garbage collection, so that collection and the ones during jobs scan only
newer objects.

A container's `memory.current` (and `docker stats` or cAdvisor usage) also counts
page cache: after browser jobs, about 300-450 MB of `file` memory in
`memory.stat` is Chromium, Firefox and library files the container has read,
plus data files. The kernel reclaims it under memory pressure, so judge the
service by `anon` memory, which returns to about 125 MB after jobs (about
105 MB at startup). The admission and browser memory checks subtract the
cgroup's inactive file cache from its usage for the same reason.

Durable webhook delivery uses a fixed worker pool and bounded due-row batches.
Retries stop at the configured total-attempt or persisted-age boundary, honor
safe `Retry-After` values for 429/503 responses, and retain inspectable failed
rows. After the delivered/failed retention window, secret-bearing columns are
scrubbed in place while the deterministic identity and terminal status remain
as reconciliation deduplication evidence. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
for exact boundaries, dead-letter reasons, restart semantics, and limitations.

## Testing

Fast checks:

```bash
poetry run ruff check src tests scripts security
poetry run pytest
```

Live Redis queue-path checks:

```bash
./scripts/run_live_redis_tests.sh
```

The live Redis runner starts an isolated Redis container on port `56379`, runs
the `live_redis` tests, and tears the container down. Regular `pytest` runs
skip those tests when that Redis instance is unavailable.

See [docs/TESTING.md](docs/TESTING.md) for the testing lanes.

## Deployment Notes

- Set `SCRAPEYARD_API_CREDENTIALS` before exposing protected endpoints.
- Keep port `8420` private. Scrapeyard is designed to be consumed by Eyebox or
  another trusted internal service, not exposed as a public API.
- Use persistent storage for `/data` and Redis append-only data.
- Treat the current service as single-instance. The queue is Redis-backed, but
  SQLite stores and local result artifacts are not a horizontally scaled
  deployment model. A second process sharing `SCRAPEYARD_DB_DIR` is rejected
  by the kernel-backed instance lock, and multi-worker server settings fail
  startup. See [docs/SCALING.md](docs/SCALING.md) for state ownership and the
  future service-split boundary.
- Store secrets in environment variables or an orchestrator secret store.
- Follow [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) before promoting a runtime
  environment.


Exact source-run recovery uses `GET /jobs/{job_id}/runs/{run_id}`. It returns the
accepted config's project/name/hash and that run's state, including queued or
unstarted cancelled deliveries. It does not substitute a newer run or limit the
lookup to the latest ten runs. Missing historical config snapshots or pruned
history return404; corrupt snapshots fail closed. The generated ad-hoc job name
is a display identity, distinct from the submitted config name.

Use `POST /jobs/{job_id}/cancel?run_id={run_id}` for owned-run cancellation. The
store checks the expected run inside the cancellation transaction; a different
current run returns409 without disabling its schedule or cancelling its worker.
204 still requires queue/worker quiescence;503/504 requires reconciliation and a
retry of the same exact cancellation. Cancellation requires the `delete` scope,
with one exception: a caller with `submit` for the job's project may cancel an
exact `run_id` of an ad-hoc job, since it may start such a run. Cancelling
without `run_id`, or cancelling a scheduled job, which also disables its
schedule, still requires `delete`.

`GET /scrape/acceptance` with the original `Idempotency-Key` and caller credential
recovers an unexpired submission receipt without POSTing or enqueueing. It uses
`submit` scope for that caller/project and returns job/run/config hash plus receipt
creation/expiry. 404 means unavailable, and never authorizes a replacement POST.
Existing retention and explicit key-reuse behavior of POST remain unchanged;
clients must persist their intent/deadline and stop when recovery is uncertain.

`execution.deadline_at` accepts an explicitly timezone-aware absolute deadline.
The worker subtracts queue wait when it loads the immutable submitted config and
uses the smaller of that remaining time and the service run-duration budget.
Expired deliveries fail through the existing budget/terminal-result path before
starting a target. Worker restart cannot grant another full duration. Cross-host
absolute deadlines require synchronized UTC clocks; the loaded worker budget
itself uses a monotonic clock. A queued run still needs an available worker or
acknowledged cancellation to become terminal.
