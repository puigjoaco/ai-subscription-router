# Quota notice (informational)

An agent can check, just before it starts a batch, what each subscription provider is likely to give it.
The dashboard answers from the cache it already keeps. The notice reuses the routing controller's eligibility
check (`routing_policy.eligible_accounts`, with a spent model-only Claude allowance still eligible, as routing
treats it). It never refreshes quota, calls the gateway, or changes a model, account, spending permission or
error handling. Nothing reads it yet. Whether agents should consult it needs a separate decision.

## Request

`GET http://127.0.0.1:8320/api/quota-notice` with `X-Router-Request: 1`, like other dashboard APIs.

```json
{"mode": "informational", "machine": "desktop", "generated_at": "…", "snapshot_at": "…",
 "snapshot_age_seconds": 12,
 "providers": {"codex": {"state": "included", "observed_at": "…", "age_seconds": 40},
               "claude": {"state": "uncertain", "reason": "stale_or_missing"}}}
```

- `machine` is the dashboard's host name. Each machine runs its own router.
- `snapshot_at` is when the dashboard last read the gateway. A provider's `observed_at` and `age_seconds`
  describe its oldest quota reading behind the state: the eligible accounts, or every account when none is.
- The response never names an account, email, key or balance.

Each provider has its own state:

| State | Meaning |
| --- | --- |
| `included` | At least one account reports included allowance. |
| `credit_only` | Only accounts allowed to spend Codex credits remain; the batch would spend paid credits. |
| `none` | No account can serve now. `reason` is `no_allowance` (allowance spent or rate-limited), `no_usable_account` (signed out, turned off or unavailable, which includes a Claude account the gateway is cooling down) or `no_accounts`. |
| `uncertain` | The data cannot decide. `reason` is `reset_pending` (waiting for the reading after a reset), `stale_or_missing` (including an account without a usable reading), `unavailable` (gateway offline or roster incomplete) or `unreadable`. |

An account on credit standby counts as unavailable, as routing treats it, until the router releases it.
A recent reading still does not guarantee room for a whole batch.

## Shadow comparison

Before anyone relies on the notice, the dashboard compares it silently with what batches actually got.
About once a minute it computes the notice and appends the states, reasons and computation time to
`/var/lib/personal-codex-router/quota-notice/<UTC date>.jsonl` (0600, in a 0700 directory, two weeks).

`GET /api/quota-notice/shadow?days=7` (1 to 14) groups each provider's subscription requests from the usage
history into batches. A batch starts after 10 idle minutes and is judged on its first 15 minutes:

| Notice before the batch | Served | Served and rate-limited | Only rate-limited |
| --- | --- | --- | --- |
| `included` | agreed | agreed | missed |
| `credit_only` | useful | useful | missed |
| `none` | false alarm | false alarm | useful |

A batch with other failures only is `unrelated`. With an `uncertain` notice the batch is `uncertain`. When no
sample was taken in the two minutes before it starts, it is `no_sample`. Batches still inside their first 15
minutes wait for a later report. A `credit_only` batch counts as useful when it was served; the report does not
check that credits were actually spent. The report gives counts only, plus
the 50th and 95th percentile and maximum computation time, which is the extra time a caller would wait.
API-key requests are excluded for the keys configured now; a key removed during the window still counts. The notice path makes no writes besides its own samples, so it cannot change
balances or routes; `tests/test_quota_notice.py` checks that it neither refreshes nor calls the gateway.

## Reverting

Remove `dashboard/quota_notice.py`, the two endpoints, the sampler in the dashboard's observer loop and the
`quota-notice` sample directory. Routing and its failure handling do not depend on them.
