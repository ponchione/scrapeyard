# Eyebox Consumer Contract

Eyebox (`../eyebox`) is Scrapeyard's sole consumer. Eyebox owns scheduling,
ingest recovery, catalog writes, and business data; Scrapeyard owns scrape
execution and result artifacts. Production pulls: scheduled runs strip
`webhook`, submit YAML to `POST /scrape` with an idempotency key, poll the
exact run, and download the results. Keep this ownership boundary and the
separate single-host deployment. Native cron, webhooks, horizontal scaling, and
metadata consolidation have no consumer requirement.

Last verified against Eyebox `847862e9` on 2026-12-15. Consumer files:
`ingest/scrapeyard_run.py`, `ingest/scrapeyard_identity.py`,
`ingest/scrapeyard_transport.py`, `ingest/scheduled_scrapeyard.py`,
`ingest/sources/scrapeyard*.py`, `ingest/pipeline/price_check.py`,
`ingest/pipeline/offer_accuracy.py`,
`scripts/ingest_ops/scrapejob_diagnostics.py`, and
`scripts/ingest_ops/pdp_alias_backfill.py`. See also
`../eyebox/DEPLOY.md` ("Scrapeyard limits") and
`../eyebox/docs/deployment-topology.md`.

## Frozen (changing any of these breaks Eyebox)

### Requests

- Eyebox authenticates with `X-API-Key`.
- It sends an `Idempotency-Key` of 74 bytes (limit: 128) on *every* request.
- Bodies are raw YAML with `Content-Type: application/x-yaml`.
- Eyebox's request cap is 256 KiB, matching `SCRAPEYARD_MAX_REQUEST_BYTES`.
- Responses must be uncompressed: Eyebox rejects any `content-encoding`.

### Endpoints

- `POST /scrape` returns `202` `{job_id, run_id, status, poll_url}`. Eyebox
  treats `400`, `401`, `403`, `413`, and `422` as permanent; anything else
  sends it to `GET /scrape/acceptance`.
- `GET /scrape/acceptance` returns `project`, `config_hash`, `job_id`, and
  `run_id`. A `404` means no unexpired receipt exists yet (an in-flight `POST`
  may commit after it) and never authorizes a replacement `POST`.
- `GET /jobs/{id}/runs/{run_id}` returns `job_id`, `project`, `name`, `run_id`,
  `config_hash`, and `status`, and must work while the run is queued. Status
  must be one of `queued`, `running`, `complete`, `partial`, `failed`, or
  `cancelled`; any other value (`deleting`, for example) is an error to Eyebox.
- `GET /results/{id}?run_id=…&latest=false` returns this envelope:
  - Top level: `job_id`, `run_id`, `status`, `project`, `name`, `config_hash`,
    `completed_at` (with a `Z` suffix), `errors[]`, `budget_error`,
    `page_cache` (Eyebox rejects `replay`), and `results`.
  - `targets[]`: `url`, `status`, `count`, `observed_count`, `pages_scraped`,
    `errors[]`, `error_type`, `error_detail`, and
    `pagination.{stop_reason,exhausted}`.
  - `targets[].debug`: `final_url`, `page_title`, `main_document_status`,
    `item_selector_count`, `classification`, `html_excerpt`, and
    `selector_counts`.
- `POST /jobs/{id}/cancel?run_id=` must return `204` for a `submit` credential
  cancelling an exact run of an ad-hoc job in its project.
- `GET /jobs/{id}`: Eyebox reads the top-level `status` (price check, accuracy).
- Public `GET /health` must return `2xx`.
- `DELETE /domains/{host}/guard` is called by `scripts/ingest_ops/pdp_alias_backfill.py`.

### Identity

- `config_hash` is the SHA-256 of the exact submitted body bytes. Never
  normalize or re-dump the body before hashing.
- `name` is the config `name`, not the suffixed ad-hoc job name.
- The same key with the same bytes replays the same `job_id` and `run_id` for
  the 24 h idempotency retention.

### Result rows

- With `group_by: merge`, rows are a flat list in config target order, each
  with `_source` set to the target host. Eyebox slices the list by each
  target's `count`.
- Injected row fields: `pricing_visibility`, `display_price_text`,
  `stock_status`, and `stock_signal`.
- Selector cardinality: no match gives `null`, one match a string, more than
  one a list.

### Strings Eyebox matches

- The run statuses listed above.
- `error_type` values: `blocked_response`, `challenge_page`, `consent_gate`,
  `login_gate`, `content_empty`, `rendered_empty`, `selector_engine_error`,
  `selector_miss`, `browser_error`, `budget_exceeded`, `http_error`,
  `http_not_found`, `navigation_timeout`, `network_error`, `proxy_rejected`,
  and `timeout`.
- Messages containing `expected at least N results, got M` or `Not attempted`.

### Config schema

- Every model uses `extra="forbid"`, so every key Eyebox sends is frozen. That
  includes all 53 files in `../eyebox/configs/*.yaml`, runtime overrides added
  by `ingest/scrapeyard_run.py` and `ingest/scheduled_scrapeyard.py`, the
  price-check job built in `ingest/pipeline/price_check.py`, and the cold-start
  probe in `scripts/hard-test-cold-start.sh`.
- Runtime-injected keys used in production:
  - Job-level `proxy` (`proxy: {url: direct}` injected by `apply_route` in
    `ingest/scheduled_scrapeyard.py`, `price_check.py`, and `offer_accuracy.py`
    for jobs that opt out of the host's default `SCRAPEYARD_PROXY_URL`).
  - `execution.deadline_at` and `execution.max_serialized_result_bytes`
    (sent by `SourceRun` under Eyebox's aligned limits contract).
- Keys Scrapeyard ignores or tolerates that remain in committed Eyebox configs:
  `schedule` on `/scrape`, `adaptive_domain` with `adaptive: false` (11
  Brownells targets), `403` in `retry.retryable_status` (11 configs),
  `execution.page_cache: record` (1 held config, `sportsmans-known-optics.yaml`),
  and the single `target:` form (cold-start probe). Tightening validation on
  any of these is a breaking change.
- `price_check.py` copies these browser keys from retailer targets, so they
  must stay valid: `timeout_ms`, `disable_resources`, `stealth`, `hide_canvas`,
  `real_chrome`, `humanize`, `os_randomize`, `geoip`, `disable_ads`,
  `useragent`, `extra_headers`, `click_selector`, `click_timeout_ms`, and
  `click_wait_ms`.

### Operating limits

The agreed production operating envelope lives in one place:
`../eyebox/DEPLOY.md` ("Scrapeyard limits") and is enforced by
`../eyebox/scripts/railway-production.py`. Change any host limit together with
that table. Eyebox caps downloads at 10 MiB (requesting `max_serialized_result_bytes`
of 5 MiB) and 5,000 rows, so any new envelope field consumes that budget.

### Deployment surface

- `SCRAPEYARD_*` environment variable names, port `8420`, `src/` layout, `sql/`
  at the repository root, and `scrapeyard.main:app`.
- Compose service names `scrapeyard`, `redis`, and `egress-probe`, and network
  `backend`.
- `.env.example` placeholders rewritten by Eyebox's hard-test scripts:
  encryption key `replace-with-…` and proxy `https://scrape-proxy.example:8443`.
- Auth scope names mirrored in `../eyebox/scripts/hard_test_env.py`
  (`KNOWN_SCOPES`).

## Free (Eyebox does not depend on these)

- `/metrics` names and labels (Eyebox does not scrape Scrapeyard).
- Response shapes of `/health/ready` and `/health/live`.
- `/errors` (used only by smoke tests).
- `GET /jobs`, `PUT /jobs/{id}`, pause, resume, trigger, and delete.
- `run_budget` and `recorded_at`; `started_at`, `completed_at`, and
  `failure_code` on the exact run.
- Webhook payload extras and signing (production strips webhooks).
- The legacy-v0 envelope (tolerated but never requested).
- Config transforms, browser options, pagination/retry variants, and detection
  knobs that Eyebox does not use.

## Verification workflow

Use a dedicated git worktree rather than mutating the main checkout (Eyebox's
local stack bind-mounts the main checkout read-only at `/opt/scrapeyard`). Run
worktree checks with `PYTHONPATH="$PWD/src"` so Python imports the worktree's
`src/` rather than an editable install pointing at the main checkout:

```sh
PYTHONPATH="$PWD/src" poetry run ruff check src tests scripts security
PYTHONPATH="$PWD/src" poetry run mypy src
PYTHONPATH="$PWD/src" poetry run pytest -W error
```

For changes that touch the contract above, also run Eyebox's client tests and
validate every committed Eyebox config against this checkout's schema:

```sh
# Eyebox client tests
(cd ../eyebox/ingest && ./.venv/bin/pytest \
  tests/test_scrapeyard_transport.py \
  tests/test_scrapeyard_identity.py \
  tests/test_scrapeyard_source.py \
  tests/test_scheduled_scrapeyard.py \
  ../scripts/tests/test_scrapejob_diagnostics.py \
  tests/test_price_check.py \
  tests/test_webhook.py \
  tests/test_integration.py)

# Validate every Eyebox config against this worktree's schema
SCRAPEYARD_PAGE_CACHE_DIR="$(mktemp -d)" PYTHONPATH="$PWD/src" poetry run python -c '
import pathlib
from scrapeyard.config.loader import load_config
for p in sorted(pathlib.Path("../eyebox/configs").glob("*.yaml")):
    load_config(p.read_text())
print("ok")'
```
