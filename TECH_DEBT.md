# Technical debt closeout

This file is the short final burn-down list before deleting `TECH_DEBT.md`
completely.

- The permanent consumer contract and verification commands now live in
  [docs/EYEBOX_CONTRACT.md](docs/EYEBOX_CONTRACT.md).
- Production release and audit history live in [CHANGELOG.md](CHANGELOG.md),
  [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md), and
  [docs/MONITORING.md](docs/MONITORING.md).
- Delete this file once the remaining items below are merged or checked off.

## Active code and CI PRs

| ID | Area | Scope |
| --- | --- | --- |
| TD-103 | API / runtime | Switch `Dockerfile` and `docker-compose.yml` Uvicorn command to `--http h11 --h11-max-incomplete-event-size 32768` so pre-auth headers/URLs are bounded on direct and container-loopback requests, with a regression test. |
| TD-113 | Storage / SQLite | In `_apply_migration` (`src/scrapeyard/storage/database.py`), set `PRAGMA foreign_keys = OFF` outside `BEGIN IMMEDIATE`, run `PRAGMA foreign_key_check` before `COMMIT` (rolling back on any violation), and restore `ON` in `finally`, preventing silent `ON DELETE CASCADE` loss if a future migration rebuilds `jobs`. |
| TD-85 *(test)* | Queue / recovery | Add a unit test exercising `_task_handler` and `get_queued_run_config` when a Redis queue delivery arrives for a job row missing from `jobs.db`. (`synchronous=NORMAL` remains accepted; Eyebox handles a post-202 `404` cleanly.) |
| TD-110 | Engine / errors | Classify `UnsafeURLError` -> `http_error`, `httpx.ProxyError` -> `proxy_rejected`, unparseable `Location` `RemoteProtocolError` -> non-retryable `http_error`, and other `httpx.TransportError` -> `network_error` before string-marker fallback in `src/scrapeyard/engine/fetch_classifier.py` and `basic_fetch.py`. |
| TD-111 | Engine / basic fetch | Normalize `browserforge`'s rotated `Sec-Fetch-*` headers after `generate_headers(browser_mode=False)` in `src/scrapeyard/engine/basic_fetch.py` (`Sec-Fetch-Site: cross-site` with referer / `none` without, `Sec-Fetch-Mode: navigate`, `Sec-Fetch-User: ?1`, `Sec-Fetch-Dest: document`), preserving explicit caller overrides. Validate before/after on Eyebox's two admitted basic jobs (`ar15discounts-known-optics`, `milehighshooting-optics`). |
| TD-108 | CI / rehearsal | Stream `docker events --filter type=image` continuously across Docker restarts in `scripts/run_deployment_rehearsal.sh` (closing the 256-event ring-buffer blind spot), guard local runs against pre-loaded images, and remove the stale pre-`dfb0f48` comment in `scripts/release_artifact.py`. |
| TD-112 | Ops / backup | Update `prune()` in `security/backup.sh` to retain both the newest `KEEP` archives and the newest archive of each of the last `KEEP` UTC days, and move `prune` after `$UPLOAD_HOOK` succeeds. |

## Remaining operator checks (production host / R2)

- **TD-19 (ingress expiry tracking):** Confirm Eyebox **production's**
  Cloudflare Access service token expiry is listed in
  `/etc/systemd/system/scrapeyard-health.service.d/edge.conf` (`--expires`),
  update [docs/MONITORING.md](docs/MONITORING.md#on-the-first-production-host)
  if separate from staging, and clean the two remaining reverse-proxy lines in
  `../eyebox/docs/deployment-topology.md`.
- **TD-21 (recovery material & R2 headroom):** Refresh `deploy.env.age` from
  the current `/etc/scrapeyard/deploy.env` and store a second copy
  off-workstation (NordPass or SOPS in `../eyebox/recovery/`), and prune
  unlocked (>35 days old) superseded releases from R2 `releases/` (keeping the
  running release `c5d1ae0` and rollback `3c076c0`) to stay inside the 10 GB
  free tier.

## Closed and pruned on 2026-12-15

- **Resolved:** `TD-17` (limits aligned and enforced under Eyebox R12), `TD-18`
  (hybrid trusted mode + IPRoyal default proxy documented in
  `docs/DEPLOYMENT.md`), `TD-20` (live alert delivery verified on owner's phone
  2026-10-29 under Eyebox R3; Prometheus retired), `TD-45` (PR #65 upgraded all
  three browsers past Chromium 136/145 and Firefox 135; Eyebox's host-venv
  contract was removed).
- **Moved to Eyebox ownership:** `TD-24` (owned by Eyebox WO-7 in
  `../eyebox/docs/scrapeyard-work-orders.md`) and `C-1`–`C-10` (consumer-side
  items belong in Eyebox's tracker).
- **Accepted / not scheduled:** `TD-48` (~75 MB steady-state backup at 60+ days
  and WO-S1/S2 resolved runtime symptoms), `TD-49` (job-level `proxy` moved to
  frozen contract; speculative feature removal rejected), `TD-86` (classic
  image store pinned with no upstream removal date), `TD-88` (browsers require
  `CAP_SYS_ADMIN`/`CAP_SYS_CHROOT` inside userns; mount/netfilter/raw blocked),
  `TD-102` (documented in `docs/SECRET_STORAGE.md`; zero admitted Eyebox
  targets use `extra_headers`), `TD-104` / `TD-106` (native cron and webhooks
  unused), `TD-105` (fail-closed on ~10 ms `SIGKILL` window; revisit only when
  editing the egress installer), `TD-109` (page cache disabled in production),
  `TD-117` (Python 3.14 supported until Oct 2030; `cp315` wheels now available
  upstream when needed).
