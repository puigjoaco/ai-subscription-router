# Usage failure reasons

The Requests API adds a nullable `failure` object with `kind`, `label`, `status_code`,
`code`, and `source`. Successful rows have `failure: null`. Failed rows without
evidence have `kind: "unknown"`. The same object appears in overview recent rows.
Labels are fixed backend text. Raw provider diagnostics never reach the API,
spool, or quarantine.

Kinds are `rate_limit`, `capacity`, `auth`, `server_error`, `dns`, `timeout`, `cancelled`,
`other`, and `unknown`. The collector classifies the queue's `fail` object before
durable storage, including capacity errors after HTTP 200. `failed` remains
authoritative. Diagnostic status can differ from downstream HTTP status and may
be synthesized by the gateway. Cancellation does not establish who cancelled.
Go lookup errors take precedence over generic 5xx and timeout labels. A DNS
lookup failure identifies the failing operation. The cause remains unknown.

`GET /api/requests?kind=dns` selects one of these reasons and implies
failed-only filtering. It combines with `provider` (including API-key groups),
`since`, `until`, `before`, and `limit`. Keep the same filters on subsequent pages.
Unknown, empty, or repeated `kind` values return HTTP 400. `kind=unknown` also
includes failed rows with NULL reasons or no reason column before migration.
The query retains the failed-row partial index for indexed time/cursor seeks.

Overview adds `usage.failure_counts` for all providers in the selected range and
`usage.providers.<provider>.failure_counts` for each provider. All nine keys are
always present. The existing Claude compatibility summary also includes these
counts. Existing top-level accounts/models/hours still describe Codex. Counts
retain existing usage-record semantics, including failed upstream attempts that
a retry may subsequently recover.

Collector migration adds nullable `status_code`, `failure_kind`, `failure_code`,
`request_id`, and `execution_id` columns under `BEGIN IMMEDIATE`. Historical failed
rows become unknown because the old allowlist discarded their evidence. It does
not match journal errors to usage rows by timestamp. Existing tokens, rows and
hourly rollups are preserved, and the usage batch/spool transaction is unchanged.

## HTTP outcomes

`scripts/collect-request-outcomes.py` separately reads only entries with the trusted
`_SYSTEMD_UNIT=cliproxyapi.service` journal field, without
calling the gateway. It can backfill an authorized destination with `--db <path>
--since '7 days ago'`. Subsequent calls resume by cursor. The existing tables
store journal positions, invocation/request IDs, timestamps, fixed event
categories and numeric status (zero when absent). The reader never records
session IDs, credential names, hosts or raw diagnostics. Existing checkpoints
and events survive upgrades. New categories accrue from the next scan.

Overview's `usage.retry_recovery` and `GET /api/retry` count unique HTTP closures
within the requested half-open interval. A warning can precede the interval.
Events must share an invocation and request ID, with the warning first in
journal order and no later in time. Multiple closures anywhere in that
invocation make the ID ambiguous. WebSocket upgrades are excluded.

| Field | Journal evidence |
|---|---|
| `recovered_requests` | HTTP 200 after at least one upstream 429 |
| `final_429_after_retry` | HTTP 429 after at least one upstream 429 |
| `final_429_without_retry_evidence` | HTTP 429 without a linked earlier upstream 429 |
| `upstream_429s` | Earlier upstream 429 attempts across all matched final HTTP statuses |
| `recovered_upstream_429s` | Subset of those attempts ending in HTTP 200 |

HTTP 200 does not prove complete stream delivery. A missing upstream warning
does not establish whether a retry occurred. The widget keeps these outcomes
separate from usage counts and shows no recovery percentage.

Events and cursor commit together in batches. Only a completed scan advances
`last_scanned_at`. A vacuumed cursor restarts coverage at `evidence_since`.
Only the latest continuous interval contributes to the linked counts, so
warnings and responses on opposite sides of a gap cannot form a recovery.
`evidence_through` gives the latest scanned event. `partial` marks ranges that
start before coverage or end beyond the completed scan, allowing three minutes
for live polling. Missing evidence gives `available: false` and null counts.

## Live overview

With a fresh scan, `sessions` counts requests by service with a single
recognized selector event, either `reused` or `new_binding`. A mixed pool
requires agreement between the credential filename prefix and model family.
Failover and ambiguous selections are excluded. `sessions_since` is the first
matched HTTP closure within the selected range and the past 24 hours. A chat
can contribute many requests. No selection is attributed to an individual
usage row.

`dns_incident` looks back 15 minutes, independently of the usage range. It
requires three distinct HTTP 5xx closures with DNS evidence within a minute
across Claude and Codex. A later HTTP 200 clears only the linked service,
including when that same request had a DNS error. The signal ends when both
services have recovered. If recent evidence or a fresh scan is missing, the
signal is omitted without asserting recovery. It never changes routing,
account eligibility or retries.

## Deployment

The full `scripts/install-operations.py` manifest ships the reader beside
`collect-usage.py`, plus `personal-codex-router-request-outcomes.service` and its
60-second timer. A full deployment enables the timer. Scoped backend/account/watch
installs leave it alone.

The oneshot runs as `User=cliproxyapi`, `Group=cliproxyapi`, with
`SupplementaryGroups=systemd-journal` granted only to this service. It shares the
normal `personal-codex-router` state directory, with `UMask=0077` and
`TimeoutStartSec=240` above the reader's 180-second internal limit.
`ProtectSystem=strict` allows state writes only under
`/var/lib/personal-codex-router`; `ProtectHome=true`, `PrivateTmp=true`,
`NoNewPrivileges=true`, an empty capability set, kernel/control-group protections,
and `RestrictAddressFamilies=AF_UNIX` isolate it from home files and network access.
The journal remains readable under `/run/log/journal` and `/var/log/journal`:
filesystem protection permits reads and the supplementary group supplies access.
PrivateTmp does not hide `/run/log/journal`; no writable journal path is needed.
The reader never follows the journal, serializes its invocations with its own
lock, and resumes a committed cursor if the initial seven-day scan needs multiple
runs. Normal usage collection keeps its existing 15-second timer and ownership;
no gateway restart or reconfiguration is needed for the reader.
