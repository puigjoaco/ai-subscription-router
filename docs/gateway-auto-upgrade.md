# Automatic gateway upgrades

`scripts/upgrade-gateway.py` (deployed to `/opt/personal-codex-router/`) upgrades
CLIProxyAPI the way the [8.1.12 runbook](gateway-upgrade-8.1.12-2026-12-02.md) did by hand:
it installs the new release next to the current one, switches only when the gateway is
idle, smoke-tests it and rolls back on its own if anything fails.

**First upgrade from 8.0.79 to 8.1.x.** Use the [manual migration](gateway-upgrade-8.1.12-2026-12-02.md#cutover--agreed-window-only),
adapting its versions, paths and checksums to the host. Set `server.server-id` during
the cutover so the first 8.1 startup leaves the config unchanged. A startup rewrite
triggers the automatic upgrader’s rollback. Remove the added field if reverting to 8.0.79.

## What runs when

`personal-codex-router-gateway-upgrade.timer` fires daily at 04:00 local time, with up to
15 minutes of random delay. It is `Persistent`, so a run missed while the desktop was off
happens at the next boot. The root oneshot
`personal-codex-router-gateway-upgrade.service`:

1. Starts `personal-codex-router-release-check.service` first, which refreshes the
   dashboard's "Gateway X is available" notice. That check has no timer of its own any more,
   so the two can't race.
2. Reads the current version from the active `zz-gateway-<version>.conf` drop-in, falling
   back to the base unit's `ExecStart` on fresh installs, and checks the live process's binary.
3. Picks the newest stable GitHub release that is newer than that, at least 24 hours old
   (`--min-age-hours`), and not rejected by an earlier rollback.
4. Downloads it into a fresh private scratch directory. The archive must match
   `checksums.txt`, and both files must match GitHub's asset digests. It then installs
   `/opt/cliproxyapi/<version>/cli-proxy-api` (root, 0755), checks that `-h` reports the
   version, and stages `zz-gateway-<version>.conf.staged`. systemd ignores a staged file.
5. Runs the pre-check. Any of the following stops the upgrade and posts "needs a manual upgrade":
   - a major-version change;
   - a `config-version` the new binary does not accept (read from its error string);
   - a live config key that the running binary recognises but the new one does not
     (matched by struct tag or by v8 path in each binary);
   - a change in the native plugin ABI (`sdk/pluginabi/types.go` at both tags; the fast-mode
     plugin needs ABI 1). An unreadable ABI is logged and retried next run without a notice.
6. Runs the [isolated gates](#isolated-gates) on the new version. If it does not pass them all, it is
   not switched to: it stays staged, one notice per version says so, and the next run checks it again.
   Passing later withdraws that notice.
   The running version gets the same check at the start of every run while its record is incomplete,
   even if GitHub cannot be reached.
7. Waits for idle until 07:30 at the latest (`--until`; at most `--wait-minutes`, default 180).
   Idle means the gateway's `GET /v8/management/observability/requests/in-flight` reports
   0 for 120 s in a row, and no thread loaded in the Codex daemon is running. A stopped
   daemon counts as idle, and any error counts as busy. Open sockets are not used, because
   every running Claude Code process keeps several keep-alive connections open even when
   idle. A run that starts after 07:30, such as a missed run at boot, only stages, pre-checks
   and validates; the switch waits for the next night.
8. Runs the same tiny Codex and Claude inference probes used after the switch. If either
   fails, it logs the baseline failure and leaves the release staged without rejecting it.
   Otherwise, it runs the regular `personal-codex-router-backup.service`, then copies config,
   auth and drop-ins (with `sha256.json` and the effective unit) to
   `/var/lib/cliproxyapi-upgrade-backups/auto-cutover-<version>-<UTC>/`. It keeps the
   last three of these. If requests resumed during the backup, it waits up to 10 more
   minutes for idle, still capped by 07:30, and otherwise stops.
9. Switches. It drains the usage queue, renames `zz-gateway-<old>.conf` to
   `zz-gateway-<old>.conf.rollback-<new>` and the staged file to `zz-gateway-<new>.conf`,
   then runs `daemon-reload` and restarts `cliproxyapi`. When the base unit selected the old
   version, only the staged file is renamed; the base unit stays available for rollback.
10. Smoke-tests the new process:
   - Management answers within 60 s.
   - The binary and `X-CPA-VERSION` match the new version.
   - The `config.yaml` SHA-256, owner and mode are unchanged.
   - `server.server-id` is in use and local KV stays disabled.
   - The effective unit's `ReadWritePaths` grants write access to `config.yaml`.
   - The process holds in memory what the file defines for local KV, retry 5/45, transient
     cooldown 15, Claude model-level cooling and the Claude and Codex `request-scoped-errors`
     rules. It reads `/v0/management/config`; the v8 endpoint only returns the file. A setting
     the file leaves out or empty is not compared.
   - `/v1/models` still lists every Codex and Claude model it listed before (including
     gpt-6.3-astra today).
   - One tiny real request succeeds on `gpt-6.2-astra` and one on `claude-haiku-5-5`
     (each is tried twice).
   - The new PID refreshes the fast-mode plugin status file.
   - The overlay catalog refresh reports both overlay paths.
   - The dashboard's `/api/health` reports a healthy gateway.
11. On success, it prunes old versions and posts one "Gateway upgraded" notice.

Results go to `/var/lib/personal-codex-router/gateway-upgrade.json`. The dashboard turns
each event into an inbox notice (`kind: gateway_upgrade`) for a week, and `router-ops.py`
delivers it to the desktop once. Rollbacks are critical, everything else is normal.
A refusal or a download failure is posted once per version pair. Never going idle posts
nothing: the version stays staged, the "available" notice stays, and the next night tries again.

## Isolated gates

Dashboard sign-in and conversation moves work only on versions where they were verified. The
upgrader runs those checks itself, so a new version no longer turns them off:

- `signin`: `tests/gateway_replace_integration.py --assume-tested`, about 50 s. Replaced Codex
  credentials survive concurrent refreshes and a restart.
- `moves`: `tests/gateway_upgrade_isolated.py --gate`, about 30 s. A session keeps its account, a
  TTL change releases the pin, a `429` or `503` fails over, and the refused account comes back into
  rotation, for Codex and Claude. The process reports from memory every setting that step 10 compares.

Both use the exact installed binary with synthetic credentials and mock providers. Each runs in a
transient systemd unit with a throwaway user, its own network and `/tmp`, no access to the homes or
the gateway's credentials, and a ten-minute limit, so it cannot reach the live gateway. Only the
gate's own `GATE PASSED <version>` line with exit status 0 counts: a skip, a timeout or a broken
harness leaves the version unvalidated.

Passes are recorded per version under `validated` in `gateway-upgrade.json`. The dashboard accepts a
version for sign-in or moves if its built-in list (`TESTED_GATEWAYS`, `MOVE_TESTED_GATEWAYS`) or that
record has it. The lists cover versions validated by hand, such as 8.1.35, 8.1.36 and 8.1.37.

## What it changes on its own

- New `/opt/cliproxyapi/<version>/` directories and `zz-gateway-*` drop-ins.
- One gateway restart per upgrade, plus one more if it rolls back.
- Backups and its state file.
- Pruning after a successful upgrade. It keeps the current version, the two older
  non-rejected versions below it, its rollback target, the base unit's version and any newer
  non-rejected staged ones. Rejected releases and their staged selectors are deleted.
  It deletes the other version
  directories, and the pure `ExecStart` selector drop-ins that point at them (parked
  `.rollback-*` and `.staged` files, and the old `model-catalog-updates.conf`
  override). A drop-in that does anything else keeps every version it names.

It restores `config.yaml` from this run's backup if startup changed its hash, keeping the
watched inode, owner and mode. It never edits auth files, accounts, routing or the dashboard,
upgrades across a major version, or installs a draft or prerelease.

## Rollback

If the switch or smoke test raises an exception, including SIGTERM, the upgrader renames
`zz-gateway-<new>.conf` back to `.staged` and the parked file back to
`zz-gateway-<old>.conf` (or lets the base unit apply again). It restores changed config bytes
from this run's backup before restarting. It then reloads, restarts, and runs
the same smoke test against the old version. The new version is added to `rejected` in
the state file, so it is never retried; a later release is. If the rollback's own smoke
test fails too, it posts a critical "check the gateway now" notice. An inference probe that
failed in the baseline is skipped during rollback. The unit allows five hours to complete
and twenty minutes for rollback after a stop; further SIGTERM signals are ignored while
rolling back. Its shared `/tmp` keeps the desktop daemon's socket symlink visible.

Manual rollback to the previous version, now and without waiting for idle:

```sh
sudo -n systemd-run --unit=pcr-gateway-rollback --wait --pipe --property=PrivateTmp=no --property=TimeoutStopSec=30min \
  /usr/bin/python3 /opt/personal-codex-router/upgrade-gateway.py --rollback
```

This also rejects the version you leave. It refuses to go below 8.1.0, because 8.0.x
rejects the `server.server-id` key; for that, follow the 8.1.12 runbook's rollback.

## Other commands

- `upgrade-gateway.py --dry-run [--version X --min-age-hours 0]`: downloads and verifies
  into scratch, runs the pre-check, and prints the switch and prune plan. It changes nothing.
- `--stage-only`: installs, stages and runs the isolated gates, then stops before waiting. With no
  newer release it only validates the running version.
- `--version X`: upgrades only to that exact stable version.
- Watch a run: `journalctl -fu personal-codex-router-gateway-upgrade.service`. One-off runs
  started with `systemd-run --unit=<name> --no-block …` log under `<name>.service`; stop one
  before it switches with `sudo -n systemctl stop <name>.service`.
- To check a build by hand, run both gates from a checkout. Without `--gate`, the second one also
  covers model routes, the Claude wire profile, the request-error rules and usage collection.
  `tests/gateway_overload_isolated.py` checks the [Codex overload rules](claude-routing.md#codex-overloads-2026-12-25).

## First run: 8.1.12 → 8.1.21 (2026-12-11)

- [v8.1.21](https://github.com/router-for-me/CLIProxyAPI/releases/tag/v8.1.21) was published
  2026-12-11 15:11 UTC. Its archive SHA-256 `a232aaf57e6cd591c66227c0b18c40e49eaba6dd65a9a50861a651cbec35f3b3`
  matches `checksums.txt` and GitHub's digest. The installed binary
  `/opt/cliproxyapi/8.1.21/cli-proxy-api` has SHA-256
  `527fac38667a14e684993afdd8fcf8c464fbadf1eeb7e4f451d845e1f7520222`.
- The pre-check passed: config-version 8, no live key dropped, and plugin ABI 1 on both
  versions. 8.1.13–8.1.21 add no config migration. The changes relevant here are Claude
  header, TLS and cloak fixes (cloaking is off here), Codex quota 429 classification and
  auth reconciliation fixes. The rest is Meta, Google, Antigravity and plugin work.
- Isolated gates on 8.1.21, run on scratch with synthetic credentials:
  - Sign-in replacement (`gateway_replace_integration.py --assume-tested`): 50/50 randomized,
    12/12 in-flight refresh races, plus the next-refresh, idle Pro→Free and restart checks.
  - Routing (`gateway_upgrade_isolated.py`): 76/76 with the candidate fixtures, including
    the Claude native wire profile, the 404/502/529 request-error rules and the TTL-change
    pin release for both providers (the move gate).
  - 8.1.21 is therefore added to `TESTED_GATEWAYS` and `MOVE_TESTED_GATEWAYS`.
  - The fast-mode and Codex WebSocket isolated harnesses were not rerun. Their version
    assertions still name 8.1.12. The live smoke test covers plugin loading.
- The automatic upgrader switched to 8.1.21 on 2026-12-11 at 20:37 -03. The smoke test
  passed. The daily timer is enabled and confirmed 8.1.21 was current on 2026-12-12.

## Astra 6.3 Persistent on 8.1.23 (2026-12-12)

[Codex 0.177.3](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/protocol/src/openai_models/reasoning_effort.rs#L36-L37)
encodes Persistent as `reasoning.effort = "disabled"` on the Responses API.
[CLIProxyAPI 8.1.23](https://github.com/router-for-me/CLIProxyAPI/blob/v8.1.23/internal/thinking/validate.go#L89-L93)
accepts that value for a Codex model advertising the Persistent mode. Leave the model catalog
and default effort unchanged. The client selects Persistent explicitly.

The SHA-256 of the official Linux amd64 archive,
`29bf9f8e78220c627e3bb04e7a9cded00daa0286e7cbdd6fb590abbd1d01ebb2`,
matches `checksums.txt` and GitHub’s asset digest. The extracted `cli-proxy-api` binary has SHA-256
`72e45fbe237c37727c0e73936dd9610957b756c7ef34339016f6f4afd61f031f`.

With synthetic accounts, `gateway_replace_integration.py --assume-tested` passed all 50
randomized replacements and 12 refresh races. `gateway_upgrade_isolated.py` passed 80 checks,
including TTL pin release for both providers and a mock upstream receiving the original
`disabled` and `high` values. These checks qualify 8.1.23 for sign-in and moves only.

On the contributor's test host, the upgrader pre-check passed, including the plugin ABI check,
and the live smoke test confirmed that the fast-mode plugin loaded. Both gates and the archive
and binary hashes were rerun here on 2026-12-12 with the same results; this deployment's smoke
test runs when the upgrader installs 8.1.23. The separate
fast-mode and Codex WebSocket harnesses were not rerun for 8.1.23.
