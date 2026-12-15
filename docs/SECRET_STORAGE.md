# Persisted Secret Protection

## Inventory and boundaries

Reusable secrets can enter a job through proxy userinfo, target URL query
tokens, browser `extra_headers`, browser/CDP URLs, webhook URL query tokens,
and webhook headers. The raw YAML historically carried all of those into
`jobs.config_yaml`. A terminal webhook intent then copied the resolved webhook
URL, headers, and payload into `webhook_deliveries`; retry error text can also
contain a URL. Those SQLite job/snapshot/outbox fields are the durable
secret-bearing boundary. Redis receives only the immutable `job_id`, `run_id`,
trigger, and non-secret delivery metadata; submitted YAML is never serialized
into an arq payload. Redis AOF files, backups, and the configured seven-day
payload lifetime therefore do not create another plaintext configuration copy.
The config `project` and `name` must remain literal and cannot be derived from
a secret reference.

New writes encrypt the complete parent YAML, an immutable
`queued_run_snapshots` YAML copy before every delivery enters Redis, the YAML
snapshot owned by every claimed or failed `job_runs` row, and the complete outbox URL, headers, payload,
and non-null retry error. The run snapshot is bound to its run ID with distinct
associated data, allowing terminal webhook repair after a scheduled parent is
updated without exposing the old configuration. Encrypting complete values
avoids relying on an incomplete sensitive-key list. During execution, resolved references also
form a run-scoped redaction set. Result/API/error/webhook serializers remove
raw and URL-encoded occurrences from the complete diagnostic payload,
including extracted records. Diagnostic URLs preserve query keys but redact
every query value and the complete fragment. Selector failures retain
operation, field, selector type, exception type, and a SHA-256 query
fingerprint, never the raw query or exception message. Result records still
contain extracted site data by design and therefore require the same access,
retention, and backup controls as any scrape output. Logs record identifiers
and exception types rather than config/header values.

Browser `extra_headers` are retained only when scheme, hostname, and
effective port exactly match the configured target. Browser interception
removes them from cross-origin requests, subdomains, and scheme changes
before the request is continued. It does **not** see a server's redirect:
the browser follows a 3xx itself, without calling the interception again,
and sends the headers on to wherever it points, another origin included. So
`extra_headers` refuse a deployment secret reference, and must not hold a
literal credential either (TD-102). The per-request address check is skipped
for that hop too. The basic fetcher, `proxy.url` and webhook headers are not
affected.

Prefer deployment references in submitted YAML:

```yaml
proxy:
  url: ${SCRAPEYARD_SECRET_PROXY_URL}
webhook:
  url: https://hooks.example.com/events
  headers:
    Authorization: ${SCRAPEYARD_SECRET_WEBHOOK_AUTH}
```

Only names beginning `SCRAPEYARD_SECRET_` are eligible for resolution. Configure
`SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST` as a JSON map from each project to the
exact names it may use. The reserved `*` project adds explicitly shared names:

```bash
export SCRAPEYARD_SECRET_REFERENCE_ALLOWLIST='{"catalog":["SCRAPEYARD_SECRET_PROXY_URL","SCRAPEYARD_SECRET_WEBHOOK_AUTH"],"*":["SCRAPEYARD_SECRET_SHARED_CA"]}'
```

Each referenced name must also be set in the application's environment. Under
`scrapeyard-release` and the deploy wrapper, a `SCRAPEYARD_SECRET_*` line in
the settings file is enough for a name the allowlist names: the wrapper hands
it to the container ([DEPLOYMENT.md](DEPLOYMENT.md#secrets)). A plain
`docker compose up` passes the allowlist and none of the secrets.

Allowing a name for a project discloses its value to every credential that
may submit to that project: a reference resolves in any string of the job,
a target or webhook URL included.

The default empty policy denies every secret reference. The config `project`
and `name` must remain literal, so neither authorization policy nor plaintext
storage paths can be derived from a secret reference.
Resolution happens each time YAML is validated/executed; the reference remains
in persisted YAML. A missing, unauthorized, empty, or shorter-than-eight-character
secret fails closed because deployment-secret output protection uses exact
substring redaction. Persisted results include a non-sensitive
`result_redaction.deployment_secret_matches` count whenever extracted result
values or group keys were changed by that protection. A
terminal webhook stores an encrypted copy of the resolved retry
request so an environment-secret rotation does not silently change an already
accepted delivery. The page cache (`execution.page_cache: record`) is plain
text, so it does not record a page that would write a resolved secret, in its
HTML, final URL, content type or click snapshots, whether as sent,
percent-encoded (up to four times over), as HTML entities, in a JSON string or
in another case. A secret the site echoes transformed otherwise (base64, say)
is not recognized, so record no run whose secrets a site may echo that way.
The URLs it records keep no userinfo.

## Encryption envelope and key configuration

Durable values use AES-256-GCM with a fresh 96-bit nonce, field/row-specific
associated data, and this text envelope:

```text
syenc:v1:<key-id>:<urlsafe-base64(nonce+ciphertext+tag)>
```

Configure a JSON keyring and one active key. Each value is URL-safe base64 for
exactly 32 random bytes:

```bash
export SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID=prod-2026-07
export SCRAPEYARD_ENCRYPTION_KEYS='{"prod-2026-07":"<base64-32-byte-key>"}'
```

Both settings are required once jobs or unsanitized webhook rows exist. The
service fails closed on a missing key, unknown envelope key ID, malformed
envelope, or authentication failure. Errors never include ciphertext or
plaintext. Encryption protects offline databases/backups; it cannot protect
against a compromised running process that holds the key.

## Existing plaintext migration

After schema migrations and before workers/scheduler start, one atomic
`jobs.db` transaction:

1. checks every existing envelope's key ID (and verifies or backfills `config_hash`), authenticating and rotating rows that are legacy plaintext, encrypted under an older key, or missing a valid SHA-256 hash;
2. encrypts every legacy job config, accepted queued snapshot, and unsanitized outbox request;
3. backfills a legacy run snapshot only when its hash proves the current parent
   is the exact configuration that run accepted (a run with a failure code is
   not legacy: a missed scheduled fire keeps no snapshot on purpose);
4. writes a SHA-256 config fingerprint used only for compare-and-set behavior;
5. rotates parent, queued-snapshot, run-snapshot, and outbox envelopes to the configured active key.

Already-current envelopes (active key ID on `job_runs`, and active key ID plus
a valid 64-hex `config_hash` on `jobs` and `queued_run_snapshots`) are skipped
without decrypting or rewriting their rows. A no-change restart therefore
performs no `UPDATE` statements and avoids unnecessary AES-GCM decryption on
startup; only plaintext, old-key envelopes, or missing/malformed config hashes
are authenticated, acquire the write lock, and rewrite rows.

Any failure rolls back the whole mutation, preserving the original rows. For
legacy plaintext, SQLite `secure_delete` is enabled and the WAL is checkpointed
and truncated after commit so a subsequent backup does not retain reusable
sentinels in old WAL cells. Make an offline backup before first migration and
test the restored copy with the intended key material.

## Rotation, backup, restore, and key loss

Rotation procedure:

1. Add the new key while retaining every old envelope key; set the new ID active.
2. Restart one instance. Startup atomically re-encrypts job and pending webhook
   state to the new active key.
3. Exercise job reads and pending webhook delivery, then back up the databases.
4. Remove retired keys and restart again. Missing old envelopes now fail closed
   instead of being skipped.

Pending webhook retries remain decryptable throughout the overlap and are
rewritten before an old key is removed. Terminal rows continue using the
existing delivered/failed retention cleanup, which removes request state and
leaves a non-secret tombstone.

Back up encryption keys separately from encrypted databases, with access and
retention at least as strict as the API credentials. A restored database opens
only with the key IDs embedded in its envelopes. Loss of all matching keys is
not recoverable: preserve the encrypted files, restore key material from the
deployment secret backup, and do not attempt destructive repair or plaintext
substitution.
