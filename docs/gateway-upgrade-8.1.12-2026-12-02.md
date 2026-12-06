# Gateway 8.1.12 upgrade preparation — 2026-12-02

**Prepared, not cut over. 8.0.79 is still live** (PID 1261172, `NRestarts=0`).
The implementation worker ran no review loop and did not commit, push, deploy the
dashboard, edit live config, activate a drop-in, reload systemd, or signal/restart
the gateway, dashboard or preview units. The coordinator reviews this change, agrees
the window with the user, and runs the cutover. The restart may happen while Claude
sessions are active; the coordinator decides that with the user (see
[Restart impact](#restart-impact)).

Selected [v8.1.12](https://github.com/router-for-me/CLIProxyAPI/releases/tag/v8.1.12),
published 2026-12-02 15:58:02 UTC, revision `1c0d1cd5fea1cb2aeda5a06358bf74ae9277a3cd`.
The live [8.0.79](gateway-upgrade-8.0.79-2026-11-19.md) is the rollback.
Synthetic evidence is in [gateway-upgrade-evaluation-v8.1.12.json](gateway-upgrade-evaluation-v8.1.12.json).

**Claude-only period.** The Codex subscription (account-a) expired on purpose,
so Codex inference returns 401 for now. The Codex account and its routes stay configured
unchanged. The post-restart checks only confirm the Codex account is still listed and
loaded, and send live requests on Claude accounts only.

## Why 8.1.12

- Releases after 8.0.79: 8.0.80 and 8.1.0–8.1.12. None is a prerelease.
- The open issues on 2026-12-02 (#8683, #8667, #8664, #8662, #8656, #8636, #8530,
  #8068, #7768) include no regression report against 8.1.10–8.1.12 that affects us:
  - #8683: Codex count_tokens tokenizer estimate for GPT-6. This existed before 8.1, is estimate-only, and Codex is off.
  - #8530: Claude OAuth refresh token expiry. This existed before 8.1; it is a feature request.
  - The rest are Antigravity, Copilot, Meta, plugin features or docs.
- Closed 8.1.x regressions were Antigravity/Gemini-only (#8646 and others).
- #8644 (v8.1.9 failing its own test suite) concerned tests only, and was fixed on dev before 8.1.10.
- #8645 (versionless builds through `buildinfo` ldflags) does not affect official assets.
  This binary prints `Version: 8.1.12` and sends `X-CPA-VERSION: 8.1.12`.
- The reverts in 8.1.1 (`X-Goog-User-Project`) and 8.1.9 (Hub 2.36.0) are Antigravity-only.
- 8.1.12 itself adds fixes we want:
  - Claude OAuth plan tier metadata (#8658).
  - Explicit scheduler rejection status/Retry-After.
  - Responses WebSocket overload 1013 close frames (#8663).
  - Claude stream finish ordering.
- **Age risk:** 8.1.12 was about five hours old when selected. If the coordinator
  prefers a soak period, 8.1.11 is the fallback, but it lacks those fixes.
  Re-check new issues just before the cutover.

## Prepared artifacts

- Official plugin-capable `CLIProxyAPI_8.1.12_linux_amd64.tar.gz`, 28,525,224 bytes, SHA-256
  `0632a5ddb077b2ed2e8be4545a555407d2117da2e976dd80ec200116817e42ec`. This matches upstream
  `checksums.txt` and GitHub's asset digest. `checksums.txt` SHA-256
  `53a3055d0adc2ea34db6421d67d65de76ed0dc6e41e6812acf77df0e74565ead` also matches its digest.
  Both were downloaded into a fresh, empty scratch directory.
- `/opt/cliproxyapi/8.1.12/cli-proxy-api`: root:root 0755, 84,400,648 bytes, SHA-256
  `7ab39886b124b7841534de2473cb56d2e06f3a645d9833b4e6587beb62f89c74`. Built with go1.26.10.
  The directory is root:root 0755.
  `-h` prints `CLIProxyAPI Version: 8.1.12, Commit: 1c0d1cd5, BuiltAt: 2026-12-02T15:58:41Z`.
- **No plugin rebuild.** fast-mode-policy is a native C/JSON ABI library, not a Go
  `plugin` package, so the host's toolchain doesn't have to match. Native ABI stays 1.
  The host JSON schema goes 10 → 11, adding only opt-in scheduler `pick.cancel` and
  `host.context.*` callbacks. Schema-6 plugins keep their negotiated behaviour.
  The installed library is used unchanged:
  `/opt/personal-codex-router/plugins/linux/amd64/fast-mode-policy-v0.2.0.so`, SHA-256
  `1261eeab031edb7b506b42f9a72be70362430cf5a6a117a9c0627ad07022a0f6`.
  It loads and registers with `policy_schema: 2`, and writes a current-PID marker.
- `/etc/systemd/system/cliproxyapi.service.d/zz-gateway-8.1.12.conf.staged`: root:root 0644, SHA-256
  `06308b9211b73dae9671f14f975d64888e49e928998e40a81b8c2a217df615d4`. systemd ignores
  the `.staged` suffix, and `NeedDaemonReload` stayed `no`. Full content:

  ```ini
  [Service]
  # Prepared 2026-12-02; ignored until the coordinator chooses a cutover window.
  # Activate only with the reviewed 8.1.12 runbook; park the 8.0.79 drop-in first.
  ExecStart=
  ExecStart=/opt/cliproxyapi/8.1.12/cli-proxy-api -config /etc/cliproxyapi/config.yaml
  ```

  As before, there is no `-local-model`, so catalog refresh stays on.
  `model-catalog-updates.conf`, `zz-config-write.conf` and all parked files are untouched.

## Verification (synthetic, scratch only)

`E=$HOME/.cache/agent-scratch/personal-codex-router/gateway-8.1`.

- Every gateway process used synthetic auth, loopback ports and a mock or rejecting proxy.
- No production OAuth file was opened, apart from reading the `disabled`/`priority`/`prefix` fields for the roster below.
- The live listener and usage queue were never called.
- Isolated suites ran through `heavy` (`tools/run-harness.sh` in scratch):

```sh
W=$PWD  # this worktree
B=/opt/cliproxyapi/8.1.12/cli-proxy-api
L=/opt/personal-codex-router/plugins/linux/amd64/fast-mode-policy-v0.2.0.so
heavy python3 -B tests/gateway_upgrade_isolated.py --binary $B --scratch "$E/h/routing" --output "$E/h/routing.json"
heavy python3 -B tests/gateway_upgrade_delta_isolated.py --binary $B --scratch "$E/h/delta" --output "$E/h/delta.json"
for s in false true; do
  heavy python3 -B tests/fast_mode_isolated.py --binary $B --library $L --response-steering $s --scratch "$E/h/fast-$s"
done
heavy python3 -B tests/codex_websockets_isolated.py --binary $B --scratch "$E/h/websockets"
heavy python3 -B tests/gateway_replace_integration.py --binary $B --assume-tested --scratch "$E/h/replace"
heavy python3 -B tests/sandbox_plugin_check.py --binary $B --library $L --output "$E/h/sandbox.json"
```

| Gate | Result on 8.1.12 |
| --- | --- |
| Routing, config, move, failover, Claude wire, usage (`gateway_upgrade_isolated`) | **76/76**. Retry 5 / interval 45 / transient cooldown 15, model-level Claude cooling, the 404 continue and 502/529 overload stop rules, and TTL-change pin release for both providers (the move gate) all pass. The Claude native profile is unchanged at 2.1.321. The unchanged collector saved **39/39** queue records, with 0 quarantined and 0 failed spools. No KV file. No unknown/removed/deprecated config warnings. |
| Delta (`gateway_upgrade_delta_isolated`, 8.0.79 checks reused) | **38/38**. Gzip/SSE, metadata policy, in-flight endpoint auth, output budgets, `uniqueItems`, tunnel realms, instruction baseline, management key rotation, no KV. |
| Fast mode, steering false / true | **107/107 HTTP cases each**, plus failover, hot reload, status lifecycle and the WebSocket warning. |
| Codex WebSockets (native Codex CLI, disposable homes) | **39 checks, 24 completed responses**, `native_skipped=False`. |
| Sign-in credential replacement | **50/50 randomized runs, 12/12 in-flight refresh races**, plus next-refresh, priority/enable sequencing, idle Pro→Free and restart persistence. Seed 190161451. |
| Equivalent systemd sandbox | Pass. The current-PID plugin marker and private-temp content-addressed `.so` mapping work under the live unit's hardening. The transient unit and its state were removed. |

A live-shaped probe (`tools/probe.py`) started each binary **without `-local-model`**, as
live does. It used a config containing all 81 live key paths: names and types were read
through a key-path-only dump, and the values were synthetic. Auth was three synthetic
Claude files (one disabled) and one Codex Pro file. Results on 8.1.12:

- **401 without a key** on `/v0/management/config`, `/v8/management/config`,
  `/v0/management/usage-queue`, `/v1/models` and `POST /v1/messages`, and also with a wrong key.
- Listener in 0.2 s, auth files in 0.24 s, models in 0.45 s. 8.0.79 took 0.5, 0.55 and 0.76 s in the same probe.
- Plugin `fast-mode-policy` 0.2.0, `policy_schema: 2`, marker PID equals the gateway PID,
  and the shadow is mapped from `/tmp/cliproxy-pluginhost/cache/…`.
- No unknown/removed/deprecated/migration warnings. No `kv.db` or bbolt file.
- Management shapes the dashboard uses are all still present:
  - `/v0/management/auth-files` has every 8.0.79 field.
  - `status` and `fields` PATCH return 200.
  - `config` exposes `request-retry`/`max-retry-interval`.
  - `usage-queue` returns a list.
  - `model-definitions/{claude,codex}` returns `{channel, models[]}`.
  - Strict `/v8/management/config` PATCH returns 200.
  - The API-key PUT round trip with `If-Match` passes on both versions: ETag is the file's SHA-256, the write is in place, and a stale ETag gets 412.
- The usage collector and queue reduction ran unchanged inside the routing gate.

### Startup config rewrite (new in 8.1.0)

8.1.0 (`69607634`) persists a server identity. At every start it locks the config, and if
`server.server-id` is missing it generates a UUID and **writes it into config.yaml in place**:
same inode, but it re-encodes the YAML document with yaml.v3 at indent 2.

- On a commented config, comments survived, the semantics were unchanged apart from the new
  key, and only spacing before inline comments was normalised.
- The live config is writable by the service (0660 plus `zz-config-write.conf`), so the
  first 8.1.12 start would rewrite it.
- When `server-id` is already present, no rewrite happens: the bytes are unchanged.
- 8.0.79 **starts and serves with `server.server-id`** (plugin marker present, 401 gates hold).
  But its **strict v8 config PATCH returns 400** (`field server not found in type config.legacyConfig`).
  That would break dashboard config writes after a rollback, so the rollback must remove the key.

New helpers in `scripts/gateway_config.py` handle both directions:
- `set_server_id()` inserts one quoted line, keeping every other byte. It refuses to
  replace a different existing id.
- `remove_server_id()` deletes only that line, whether it is our quoted line or the gateway's plain one.

Checked against the real binaries:
- 8.1.12 on a helper-preset config: no rewrite, strict PATCH 200.
- 8.0.79 on the helper-removed config: strict PATCH 200.

Both helpers have unit tests.

### Live config key assessment

Only key paths and types were dumped, plus booleans, integers and a few non-secret
strings. No key, token or secret value was printed.

- All 81 present paths are recognised by 8.1.12, with no migration warning; no change is needed.
- Present KV: `server.kv-store.disabled: true`. KV-disabled semantics are unchanged. The only
  KV change is an optional `thought-signature-ttl`; no `kv.db` was created.
- Retry, cooldown, model-level cooling, `oauth.request-scoped-errors.claude` (404 continue,
  502/529 stop), `routing.session-affinity*`, round-robin and `force-model-prefix: false`
  are unchanged in source and pass the gates.
- `upstream.claude.header-defaults.stabilize-device-profile` is **false** live, so the 8.1.12
  billing/User-Agent alignment (`d30609e1`) and the 8.1.11 cloak entrypoint/prefix options
  (unset) don't apply.
- New optional keys (all unset, default off):
  - `server.server-id` (auto-added, see above).
  - `routing.session-affinity-rebind-on-models`.
  - Claude `cloak.*` entrypoint and system-prompt prefix.
  - KV `thought-signature-ttl`.
  - Antigravity refresh, AICode and probe options.
  - Gemini `allow-vertex-signatures`.

## Assessment of 8.0.80 → 8.1.12

14 tags and 408 non-merge commits; diff SHA-256 `fa75e0a6…c3e5`. Most of the volume is
Antigravity/Gemini/Interactions translators, Home and plugin executors, and tests. Source
focus was on config, management, pluginhost, auth storage, watcher, registry, Claude auth
and WebSockets. This is a compatibility assessment, not an audit of every line.

### Decisions and risks, ranked

1. **Startup config rewrite and rollback compatibility (handled).** The first start adds
   `server.server-id`, and 8.0.79's strict PATCH rejects it. Decision: the cutover pre-sets the
   id with the same-inode helper, so 8.1.12 doesn't re-encode the live file and the gateway's
   rewrite is a no-op. The rollback removes the line before starting 8.0.79. It keeps
   `kv-store.disabled`, which 8.0.79 accepts. Also new: `X-CPA-SERVER-ID` on authenticated
   management responses and `GET /v8/management/server/server-id`.
2. **Very fresh release.** See [Why 8.1.12](#why-8112). Re-check issues before the window.
3. **Restart drops in-flight work and affinity.**
   - `server.shutdown-timeout` is still 0, so active Claude streams are cut.
   - With KV disabled, session/affinity pins are lost, as on every restart.
   - 8.1.8 now waits for in-flight auto-refresh saves at shutdown. This is safer, but stop can take slightly longer.
   - Open PR #8665: on 8.0.79 too, requests in the ~0.2–0.5 s between listener bind and model
     registration can get a non-retryable `400 unknown provider`. The post-restart wait therefore
     also waits for a non-empty model list.
4. **Auth files are now written atomically** (8.1.8 `6021aba9`): temp file, fsync, rename in the auth dir.
   - The auth dir is the service's own 0700 StateDirectory, so it is writable, and the replacement gate passed.
   - Inodes now change on each save, and short-lived non-`.json` temp files can appear in `/var/lib/cliproxyapi/auth`. The backups and the dashboard don't depend on either.
   - The config file is still edited in place. 8.1.0 adds advisory locks for gateway reads and writes. Our out-of-process same-inode helpers don't take that lock, which is why the runbook edits config only while timers are paused and the dashboard is idle or stopped.
   - 8.1.8's watcher now survives an atomic rename of config.yaml. It isn't needed, but it's harmless.
5. **Claude OAuth tier metadata** (8.1.12 `e9b7e9ac`).
   - Claude credential files may gain `organization_type` and `rate_limit_tier` after a refresh or re-login.
   - They are exposed only on `GET /v8/management/credentials`; the v0 `auth-files` shape the dashboard reads is frozen.
   - The dashboard's plan badge reads the same fields from its own profile call (`dashboard/subscriptions.py`), so nothing changes for it.
   - Rollback risk is low: 8.0.79 ignores unknown JSON fields.
6. **Session/affinity behaviour changes** (8.1.1, 8.1.5, 8.1.10, 8.1.11). These are behaviour changes in pinning, not config changes:
   - subagent identities are isolated for header-based sessions;
   - message-hash continuations become aliases;
   - LCP lineage is kept on retryable failure;
   - per-model rebind is opt-in.

   Also new is `DELETE /v8/management/routing/session-affinity`, which the dashboard doesn't use.
   The TTL-change pin release the move gate depends on still passes for both providers.
7. **Terra catalog removal is irrelevant to us.** 8.1.4 (`5b857ecc`) removes `gpt-6.1-terra`
   only from the `codex-free` section of the embedded models.json. `codex-pro`, -plus and -team
   still list it in the embedded copy and in the live remote catalog. The live Codex account
   (account-a) is a Pro file, so the Terra route keeps working once the subscription is
   renewed on Pro. If it were renewed on a Free plan, Terra wouldn't be offered by either 8.0.79's
   refreshed catalog or 8.1.12.
8. **Plugin host.**
   - 8.1.7/8.1.10 improvements to scheduler routing, hot reload and cancellation are for scheduler plugins; ours is an interceptor.
   - The v0.1.2 file still can't be removed from read-only `/opt`; this warning is expected and pre-existing.
   - Open PR #8640 (prefix/priority loss on *plugin-owned* credential saves) does not affect built-in Claude/Codex credentials. The replacement gate confirmed priority and enable sequencing.
9. **WebSockets (T3 hub).** These are Codex-only, so idle during the Claude-only period.
   - 8.1.6 renews the read deadline on heartbeats (the fix for the 300 s timeouts, #8514).
   - 8.1.12 sends 1013 and `response.failed` on upstream overload.
   - 8.1.3 handles nil auth.
   - The WebSocket gate passed. Keep `upstream.codex.response-steering: false`.
10. **Codex refresh under sandboxing.** Open PR #8609 (claim fsync of `/` failing under `ProtectSystem`/`ProtectHome`) also applies to 8.0.79. Our system unit's sandbox gate passed, and live refreshes worked on 8.0.79. Watch the first Codex refresh after renewal for `refresh_outcome_unknown: claim`.

### Release-by-release

| Tag / revision | Material assessment |
| --- | --- |
| v8.0.80 / `f5c5681a8361` | Cancellation/Retry-After cooldown consistency; stream bootstrap header/identity preservation; Claude foreign advisor block stripping; gzip request bodies on Claude routes; credential-scoped plugin after-auth termination (opt-in). |
| v8.1.0 / `6960763455c4` | **Persisted `server.server-id`** with startup rewrite; Codex atomic temp-file sync; stream cancel/stall fixes; disabled/terminal 401 preserved through reconciliation; affinity lookup honours scheduler plugins. |
| v8.1.1 / `6eb8554f0ede` | Header-session subagent identity isolation; Claude adjacent thinking blocks; cache_control on Responses tool outputs; Antigravity-only revert. |
| v8.1.2 / `85225381d899` | Thinking budget/level clamping; Claude invalid budgets disabled; max-token finish reason; parent affinity preserved after fork failure. |
| v8.1.3 / `8cd6817b831f` | Claude advisor prompt placement; Codex nil-auth WebSocket guard; Codex display-name and fallback model visibility; signature cache group normalisation. |
| v8.1.4 / `38fe929502f1` | `gpt-6.1-terra` removed from **codex-free only**; Home plugin executors; translator fixes. |
| v8.1.5 / `13d87daf65d1` | Executor key normalisation; YAML save keeps explicit false pointer bools; OAuth map key merge determinism; message-hash continuations as session aliases; Codex null reasoning effort. |
| v8.1.6 / `0aaf6d1c3a9e` | Codex WebSocket read-deadline renewal on heartbeats (300 s timeout fix). |
| v8.1.7 / `47f18e4d82bd` | Scheduler plugin routing preserved across reconfigure and hot reload. |
| v8.1.8 / `dbe641f286a4` | **Atomic auth-file writes**; config watch survives atomic rename; shutdown waits for in-flight refresh saves; Codex in-stream billing quota failover; unavailable-flag reconciliation. |
| v8.1.9 / `bdf40d5214b3` | Codex zero-byte refresh failures classed as pre-send; base64 allocation reduction; plugin stream usage reconciliation; Antigravity-only revert. Tag tests fixed on dev (#8644). |
| v8.1.10 / `5a7bc06238d8` | Codex client terminal-event recognition; per-credential alias PATCH applies immediately; v8 session-affinity release endpoint; LCP lineage on retry; Claude chat tool-argument streaming. |
| v8.1.11 / `52532d8f3d08` | Optional Claude cloak entrypoint/system-prompt prefix; per-model `session-affinity-rebind-on-models` (opt-in). |
| v8.1.12 / `1c0d1cd5fea1` | Claude OAuth plan tier on v8 credentials; overload 1013 on Responses WebSocket; scheduler rejection status; billing/UA alignment under `stabilize-device-profile` (off here); Claude stream finish ordering. |

## Live baseline and roster

- Gateway: PID **1261172**, `/opt/cliproxyapi/8.0.79/cli-proxy-api`, `NRestarts=0`, `NeedDaemonReload=no`.
- Active drop-ins: `model-catalog-updates.conf`, `zz-config-write.conf`, `zz-gateway-8.0.79.conf`.
- Auth files, all enabled:
  - Claude: account-b (priority 0), mjgamedesign (priority 100) and **account-a (priority 0)**.
  - Codex: account-a (Pro).
  - Antigravity: account-a.
- The brief expected two Claude accounts; **three Claude files are enabled.** All three are
  the user's active subscriptions, so the smoke below tests each one, temporarily disabling
  the other enabled Claude files for each request.

## Worktree changes

All changes are uncommitted on `gateway-upgrade-8.1` from main `80d4b70`.

- `scripts/gateway_config.py`: `set_server_id()`, `remove_server_id()`.
- `tests/test_gateway_config.py`: two tests for the helpers.
- `dashboard/signin.py`, `dashboard/server.py`: add `8.1.12` to the sign-in and move tested
  allowlists, only after the replacement and move gates passed. Account-add is left out: neither gate
  exercises its OAuth endpoints, which changed upstream in 8.1.x, so the dashboard keeps its
  "not tested" note for adding accounts on 8.1.12.
- `tests/test_signin_retry.py`, `tests/test_move_conversations.py`:
  the allowlist tables, including the refused `8.1.12-dirty`, `8.1.12-dev` and `8.1.11`.
- `tests/gateway_upgrade_isolated.py`, `tests/gateway_upgrade_delta_isolated.py`,
  `tests/fast_mode_isolated.py`, `tests/codex_websockets_isolated.py`: accept 8.1.12 and reuse the 8.0.79 candidate checks.
- `docs/gateway-upgrade-8.1.12-2026-12-02.md` and `docs/gateway-upgrade-evaluation-v8.1.12.json`.
- `docs/account-access.md` and `docs/move-conversations-2026-10-17.md`: the allowlist mentions.

The release checker, install-operations and the example config/unit are unchanged.
The example still names 8.0.79; update it after the cutover if wanted. The deployed
`/opt/personal-codex-router/dashboard/{signin,server}.py` are byte-identical
to main `80d4b70`, so the cutover installs exactly the allowlist change.
The installed `/opt/personal-codex-router/gateway_config.py` differs from main.
The runbook runs the helpers from the reviewed checkout, as last time, and doesn't install that file.

## Cutover — agreed window only

**Do not run these as preparation.**

1. Finish the review loop, then merge and pull the reviewed tree. Run from that checkout.
2. Re-check upstream issues for 8.1.12.
3. Agree with the user whether to restart while Claude sessions are active. Ideally Mac and desktop clients are idle; pending dashboard sign-ins must be finished.
4. Check every `CLAUDE_SMOKE` account on the dashboard just before the window. Drop from the
   list any account whose 5-hour or weekly limit is spent (or whose sign-in has expired), and
   note it: that account's smoke request would fail for a reason unrelated to the upgrade and
   point to an unnecessary rollback.
5. Do not run `install-operations.py`: even `--account-access-only` re-renders and restarts the dashboard and preview units, and drops the iPhone 12's preview access.

Preflight (keep these shell variables for the later blocks):

```sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"  # reviewed checkout containing this record
printf '%s  %s\n' 7ab39886b124b7841534de2473cb56d2e06f3a645d9833b4e6587beb62f89c74 /opt/cliproxyapi/8.1.12/cli-proxy-api | sha256sum -c -
printf '%s  %s\n' 4968bd27b04f813849add020b95a26dc7abf3e30810b97d291c0d88f495fe601 /opt/cliproxyapi/8.0.79/cli-proxy-api | sha256sum -c -
printf '%s  %s\n' 1261eeab031edb7b506b42f9a72be70362430cf5a6a117a9c0627ad07022a0f6 /opt/personal-codex-router/plugins/linux/amd64/fast-mode-policy-v0.2.0.so | sha256sum -c -
D=/etc/systemd/system/cliproxyapi.service.d
sudo -n test -f $D/zz-gateway-8.1.12.conf.staged
sudo -n test ! -e $D/zz-gateway-8.1.12.conf
sudo -n test -f $D/zz-gateway-8.0.79.conf
sudo -n test ! -e $D/zz-gateway-8.0.79.conf.rollback-8.1.12
systemctl show cliproxyapi -p MainPID -p ExecStart -p DropInPaths
sudo -n python3 -B scripts/check-codex-websockets.py
# The deployed dashboard files must still equal main 80d4b70, or the install below would revert other work.
for f in signin.py server.py; do git show 80d4b70:dashboard/$f | sudo -n cmp -s - /opt/personal-codex-router/dashboard/$f || { echo "STOP: deployed dashboard/$f differs from 80d4b70"; exit 1; }; done
python3 -B -m unittest discover -s tests -p test_gateway_config.py -q
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
CUTOVER_DIR=/var/lib/cliproxyapi-upgrade-backups/cutover-8.1.12-$STAMP
DASH_BACKUP=/var/lib/personal-codex-router-backups/dashboard-8.1.12-$STAMP
sudo -n install -d -o root -g root -m 0700 "$CUTOVER_DIR" "$DASH_BACKUP"
sudo -n python3 - "$CUTOVER_DIR" <<'PY'
import json, subprocess, sys
from pathlib import Path
system = ['personal-codex-router-' + u for u in ('usage.timer', 'preference.timer', 'ops.timer', 'backup.timer', 'request-outcomes.timer', 'provider-status.timer', 'retention.timer', 'release-check.timer', 'move.path', 'dashboard.service')]
active = lambda unit: subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0
(Path(sys.argv[1]) / 'resume-system.json').write_text(json.dumps([u for u in system if active(u)]))
(Path(sys.argv[1]) / 'before-service.txt').write_bytes(subprocess.check_output(['systemctl', 'show', 'cliproxyapi', '-pMainPID', '-pExecStart', '-pActiveEnterTimestamp']))
PY
python3 - <<'PY' | sudo -n tee "$CUTOVER_DIR/resume-user.json" >/dev/null
import json, subprocess
units = ['personal-codex-router-' + u for u in ('claude-usage.timer', 'claude-b-usage.timer', 'claude-keepalive.timer')]
print(json.dumps([u for u in units if subprocess.run(['systemctl', '--user', 'is-active', '--quiet', u]).returncode == 0]))
PY
```

Pause timers and path units, then wait for running invocations rather than killing them.
If anything fails after this point, use the rollback and resume blocks; never leave timers paused.

```sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"  # same reviewed checkout as preflight
: "${CUTOVER_DIR:?run every block in the preflight shell}" "${DASH_BACKUP:?run every block in the preflight shell}" "${D:?run every block in the preflight shell}"
sudo -n systemctl stop personal-codex-router-usage.timer personal-codex-router-preference.timer personal-codex-router-ops.timer personal-codex-router-backup.timer personal-codex-router-request-outcomes.timer personal-codex-router-provider-status.timer personal-codex-router-retention.timer personal-codex-router-release-check.timer personal-codex-router-move.path
systemctl --user stop personal-codex-router-claude-usage.timer personal-codex-router-claude-b-usage.timer personal-codex-router-claude-keepalive.timer
python3 - <<'PY'
import subprocess, time
units = ['personal-codex-router-' + u for u in ('usage.service', 'preference.service', 'ops.service', 'backup.service', 'request-outcomes.service', 'provider-status.service', 'retention.service', 'release-check.service', 'move.service')]
user = ['personal-codex-router-' + u for u in ('claude-usage.service', 'claude-b-usage.service', 'claude-keepalive.service')]
deadline = time.monotonic() + 330
while True:
    states = [subprocess.check_output(['systemctl', *(['--user'] if is_user else []), 'show', u, '-pActiveState', '--value'], text=True).strip() for is_user, names in ((False, units), (True, user)) for u in names]
    if all(s in ('inactive', 'failed') for s in states):
        break
    if time.monotonic() >= deadline:
        raise SystemExit('An invocation did not finish; recover without cutting over')
    time.sleep(1)
PY
sudo -n test ! -e /run/personal-codex-router-move-request/request
# Drain the in-memory usage queue, take the regular backup, then private copies.
sudo -n systemctl start personal-codex-router-usage.service
sudo -n python3 /opt/personal-codex-router/router-backup.py run
sudo -n python3 - "$CUTOVER_DIR" <<'PY'
import hashlib, json, subprocess, sys
from pathlib import Path
b = Path(sys.argv[1])
for source, name in [('/etc/cliproxyapi', 'config'), ('/var/lib/cliproxyapi/auth', 'auth'),
                     ('/etc/systemd/system/cliproxyapi.service.d', 'dropins'),
                     ('/opt/personal-codex-router/dashboard', 'dashboard')]:
    subprocess.run(['cp', '-a', source, str(b / name)], check=True)
(b / 'effective-unit.txt').write_bytes(subprocess.check_output(['systemctl', 'cat', 'cliproxyapi']))
(b / 'sha256.json').write_text(json.dumps({str(p.relative_to(b)): hashlib.sha256(p.read_bytes()).hexdigest() for p in b.rglob('*') if p.is_file()}, indent=2))
print('Fresh private backups:', b)
PY
# Stop the dashboard now; it stays stopped until the post-restart checks pass.
sudo -n systemctl stop personal-codex-router-dashboard.service
# Pre-set 8.1's server identity in place (same owner/mode/inode). 8.1.12 then has
# nothing to rewrite, so the live file is never re-encoded. Values are never printed.
sudo -n python3 - "$PWD/scripts" "$CUTOVER_DIR" <<'PYID'
import hashlib, json, stat, sys, uuid
from pathlib import Path
import yaml
sys.excepthook = lambda *_: print('Server-id edit failed; inspect privately and recover before proceeding', file=sys.stderr)
sys.path.insert(0, sys.argv[1])
import gateway_config
path = Path('/etc/cliproxyapi/config.yaml')
metadata = lambda s: {'uid': s.st_uid, 'gid': s.st_gid, 'mode': stat.S_IMODE(s.st_mode), 'inode': s.st_ino}
before = path.stat()
with (Path(sys.argv[2]) / 'config-before-server-id-stat.json').open('x') as stream:
    json.dump(metadata(before), stream)
original = path.read_bytes()
candidate = gateway_config.set_server_id(original, str(uuid.uuid4()))
gateway_config.write_same_inode(path, candidate, original)
assert metadata(path.stat()) == metadata(before), 'Owner/mode/inode changed'
c = yaml.safe_load(path.read_bytes())
assert gateway_config.SERVER_ID.fullmatch(c['server']['server-id'])
assert c['server']['kv-store']['disabled'] is True and c['management']['allow-remote'] is False
(Path(sys.argv[2]) / 'config-pre-restart.sha256').write_text(hashlib.sha256(path.read_bytes()).hexdigest())
print('server-id preset; KV disabled; management loopback-only; owner/mode/inode unchanged')
PYID
# 8.0.79 is still running and still serves with the key (only its strict PATCH would refuse it).
sudo -n python3 -B scripts/check-codex-websockets.py
# Targeted dashboard install: only the two allowlist files, with private backups.
for f in signin.py server.py; do
  sudo -n install -o root -g root -m 0644 /opt/personal-codex-router/dashboard/$f "$DASH_BACKUP/$f"
  sudo -n install -o root -g root -m 0644 dashboard/$f /opt/personal-codex-router/dashboard/$f
done
# Select 8.1.12 and restart once.
sudo -n mv -T $D/zz-gateway-8.0.79.conf $D/zz-gateway-8.0.79.conf.rollback-8.1.12
sudo -n mv -T $D/zz-gateway-8.1.12.conf.staged $D/zz-gateway-8.1.12.conf
sudo -n systemctl daemon-reload
sudo -n systemctl restart cliproxyapi
systemctl is-active cliproxyapi
systemctl show cliproxyapi -p MainPID -p ExecStart -p DropInPaths
```

There is no `install-operations.py`, preview restart or `site.json` change. `daemon-reload`
is allowed only here. Never activate both gateway drop-ins at once: `zz-gateway-8.1.12.conf`
sorts after `zz-gateway-8.0.79.conf` and would silently win.

### Restart impact

The last live restart (2026-11-21) stopped in 0.15 s, and the new process bound `:8317`
about 0.27 s after systemd started it. The 8.1.12 probe binds in about 0.2 s and registers
models about 0.25 s later.

- **Expected inference outage: about 1 s, and under 3 s**, counting `restart`, binding and model registration.
- Shutdown can take longer only if a credential refresh save is in flight (8.1.8 waits for it).
- During the outage, new requests get connection refused. In the short registration window they may get `400 unknown provider`.
- Streams in flight when the restart happens are cut, and in-memory affinity pins are lost.

Active Claude Code sessions retry or show one failed turn. T3 Codex sessions are idle in the
Claude-only period.

## Post-restart checks — before resuming clients

The live check uses real Claude inference. For each Claude account in `CLAUDE_SMOKE`, it
temporarily disables every other enabled Claude file and restores it in `finally`. It never
enables a previously disabled account. Codex gets no inference, because the expected 401
would prove nothing. Run this only in the agreed window.

```sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"  # same reviewed checkout as preflight
: "${CUTOVER_DIR:?run every block in the preflight shell}" "${DASH_BACKUP:?run every block in the preflight shell}" "${D:?run every block in the preflight shell}"
# Wait up to 60 s for management to answer 401 and for the model list to fill.
python3 - <<'PY'
import time, urllib.error, urllib.request
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
deadline = time.monotonic() + 60
while True:
    try:
        client.open('http://127.0.0.1:8317/v0/management/config', timeout=5)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            break
    except OSError:
        pass
    if time.monotonic() >= deadline:
        raise SystemExit('Gateway management did not answer within 60 s; roll back')
    time.sleep(0.5)
PY
sudo -n test ! -e /var/lib/cliproxyapi/auth/kv.db
sudo -n python3 - "$CUTOVER_DIR" <<'PY'
import hashlib, json, subprocess, sys, time, urllib.request, uuid, yaml
from pathlib import Path
sys.excepthook = lambda *_: print('Smoke check failed; inspect privately and follow rollback', file=sys.stderr)
CLAUDE_SMOKE = ('account-b@', 'mjgamedesign@', 'account-a@')
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
cfg_path = Path('/etc/cliproxyapi/config.yaml')
assert hashlib.sha256(cfg_path.read_bytes()).hexdigest() == (Path(sys.argv[1]) / 'config-pre-restart.sha256').read_text(), 'Startup rewrote config'
c = yaml.safe_load(cfg_path.read_bytes())
management_key = Path('/etc/cliproxyapi/dashboard-management-key').read_text().strip()
def call(path, body=None, management=False, method=None):
    key = management_key if management else c['access']['api-keys'][0]
    req = urllib.request.Request('http://127.0.0.1:8317' + path, data=json.dumps(body).encode() if body is not None else None, method=method,
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'session_id': str(uuid.uuid4())})
    with client.open(req, timeout=90) as r:
        if management:
            assert r.headers['X-CPA-VERSION'] == '8.1.12'
            assert r.headers['X-CPA-SERVER-ID'] == c['server']['server-id']
        return json.load(r)
def mgmt(path, body=None, method=None):
    return call('/v0/management' + path, body, True, method)
deadline = time.monotonic() + 30
while not call('/v1/models')['data']:
    assert time.monotonic() < deadline, 'Model registration did not finish'
    time.sleep(0.5)
rows = mgmt('/auth-files')['files']
codex = [r for r in rows if r.get('type') == 'codex']
assert len(codex) == 1 and not codex[0].get('disabled'), 'Codex account must still be listed and enabled (inference not tested: plan expired)'
claude = sorted([r for r in rows if r.get('type') == 'claude'], key=lambda r: r['name'])
targets = [r for r in claude if any(t in r['name'] for t in CLAUDE_SMOKE)]
assert len(targets) == len(CLAUDE_SMOKE) and all(not r.get('disabled') for r in targets), 'Smoke accounts missing or disabled'
before = {r['name']: (r['auth_index'], r.get('priority', 0), r.get('prefix', ''), r.get('disabled', False)) for r in rows}
for index, target in enumerate(targets):
    peers = [r for r in claude if r is not target and not r.get('disabled')]
    try:
        for peer in peers:
            mgmt('/auth-files/status', {'name': peer['name'], 'disabled': True}, 'PATCH')
        enabled = [r for r in mgmt('/auth-files')['files'] if r.get('type') == 'claude' and not r.get('disabled')]
        assert len(enabled) == 1 and enabled[0]['auth_index'] == target['auth_index']
        result = call('/v1/messages', {'model': 'claude-haiku-5-5', 'max_tokens': 32, 'stream': False, 'messages': [{'role': 'user', 'content': 'Reply only UPGRADE_OK.'}]})
        assert any('UPGRADE_OK' in p.get('text', '') for p in result.get('content', []))
        print('claude smoke account', index + 1, 'passed')
    finally:
        for peer in peers:
            mgmt('/auth-files/status', {'name': peer['name'], 'disabled': False}, 'PATCH')
after = {r['name']: (r['auth_index'], r.get('priority', 0), r.get('prefix', ''), r.get('disabled', False)) for r in mgmt('/auth-files')['files']}
assert after == before, 'Account roster or routing metadata changed'
pid = int(subprocess.check_output(['systemctl', 'show', 'cliproxyapi', '-pMainPID', '--value']))
assert Path(f'/proc/{pid}/exe').resolve() == Path('/opt/cliproxyapi/8.1.12/cli-proxy-api')
status = json.loads(Path('/var/lib/cliproxyapi/fast-mode-plugin-status.json').read_text())
assert status['pid'] == pid and status['plugin'] == 'fast-mode-policy' and status['version'] == '0.2.0' and status.get('policy_schema') == 2 and not status.get('disabled')
assert '/cliproxy-pluginhost/' in Path(f'/proc/{pid}/maps').read_text()
assert not Path('/var/lib/cliproxyapi/auth/kv.db').exists()
assert c['management']['allow-remote'] is False and c['server']['kv-store']['disabled'] is True
print('8.1.12 smoke passed: Claude accounts, Codex listed, roster unchanged, plugin marker current, no KV; no credentials displayed')
PY
curl --silent --noproxy '*' --output /dev/null --write-out '%{http_code}\n' http://127.0.0.1:8317/v1/models
curl --silent --noproxy '*' --output /dev/null --write-out '%{http_code}\n' http://127.0.0.1:8317/v0/management/config
sudo -n systemctl start personal-codex-router-usage.service
sudo -n systemctl start personal-codex-router-dashboard.service
python3 - <<'PY'
import json, time, urllib.request
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
deadline = time.monotonic() + 60
while True:
    try:
        req = urllib.request.Request('http://127.0.0.1:8320/api/health', headers={'X-Router-Request': '1'})
        with client.open(req, timeout=5) as r:
            if json.load(r)['health']['gateway']['status'] == 'healthy':
                break
    except (OSError, ValueError, KeyError):
        pass
    if time.monotonic() >= deadline:
        raise SystemExit('Dashboard did not report a healthy gateway within 60 s')
    time.sleep(1)
print('Dashboard healthy on 8.1.12')
PY
systemctl show personal-codex-router-usage.service -p Result -p ExecMainStatus
```

Expect 401 from both `curl` lines. The usage service must finish successfully and show fresh
Claude rows for each smoked account in the existing database. Never add a second live
usage-queue reader. Inspect only the new PID's version, startup and warning lines, and keep
raw logs private. These warnings are expected:
- the v0.1.2 cleanup `permission denied`;
- Antigravity/npm version refresh failures if they happen;
- superseded model-registration notices.

Resume only the units that were active before:

```sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"  # same reviewed checkout as preflight
: "${CUTOVER_DIR:?run every block in the preflight shell}" "${DASH_BACKUP:?run every block in the preflight shell}" "${D:?run every block in the preflight shell}"
sudo -n python3 - "$CUTOVER_DIR" <<'PY'
import json, subprocess, sys
from pathlib import Path
units = json.loads((Path(sys.argv[1]) / 'resume-system.json').read_text())
if units:
    subprocess.run(['systemctl', 'start', *units], check=True)
PY
sudo -n cat "$CUTOVER_DIR/resume-user.json" | python3 -c 'import json,subprocess,sys; u=json.load(sys.stdin); subprocess.run(["systemctl","--user","start",*u],check=True) if u else None'
systemctl is-active cliproxyapi personal-codex-router-dashboard personal-codex-router-usage.timer personal-codex-router-preference.timer personal-codex-router-move.path
systemctl show personal-codex-router-usage.service personal-codex-router-preference.service -p Id -p Result -p ExecMainStatus
```

Then check the following:
- After the next collection and preference cycle: healthy collection and no routing drift.
- In the dashboard:
  - The Claude cards (with plan badges) and the Codex card are shown; the Codex card's expired state is expected.
  - Routing controls, recent usage and navigation work.
  - Moves and sign-in are enabled, now that 8.1.12 is allowlisted.
- Network:
  - The gateway still listens on `*:8317` behind the nftables guard.
  - Management and the dashboard stay loopback-only.
  - **From the Mac:** a Claude request reaches inference over Tailscale, and management/dashboard work over SSH.

Keep Codex WebSockets as configured, with response steering off.

## Rollback to 8.0.79

If a gate fails, keep clients idle, keep diagnostics private, and restore any temporarily
disabled flag first (the smoke's `finally` does this).

- 8.0.79 accepts `kv-store.disabled`, so that key stays.
- `server.server-id` must go before 8.0.79 runs, because its strict PATCH refuses it.
- Stop 8.1.12 before editing, so it can't race the edit.
- The dashboard allowlists keep 8.0.79, so the new dashboard files can stay.
  `$DASH_BACKUP` holds the previous ones if they're wanted anyway.
- Restore no config or OAuth files: refreshed tokens and later routing changes must survive.

```sh
# Works from a fresh shell in the checkout: no preflight variables; stops outside it or on an unexpected executable.
cd "$(git rev-parse --show-toplevel)" && test -f scripts/gateway_config.py || { echo "STOP: run from the reviewed checkout"; exit 1; }
D=/etc/systemd/system/cliproxyapi.service.d
RESTART_GATEWAY=$(sudo -n python3 - <<'PYSTATE'
import subprocess
from pathlib import Path
pid = int(subprocess.check_output(['systemctl', 'show', 'cliproxyapi', '-pMainPID', '--value']))
if pid:
    exe = str(Path(f'/proc/{pid}/exe').resolve(strict=True))
    assert exe in ('/opt/cliproxyapi/8.0.79/cli-proxy-api', '/opt/cliproxyapi/8.1.12/cli-proxy-api'), 'Unexpected executable; inspect privately'
    print('yes' if exe.endswith('/8.1.12/cli-proxy-api') else 'no')
else:
    print('yes')
PYSTATE
)
case "$RESTART_GATEWAY" in yes|no) ;; *) echo "STOP: unexpected gateway state; inspect privately"; exit 1 ;; esac
if [ "$RESTART_GATEWAY" = yes ]; then
  sudo -n systemctl start personal-codex-router-usage.service || echo 'Usage drain failed; uncollected smoke records will be lost'
  sudo -n systemctl stop cliproxyapi
fi
{ sudo -n python3 - "$PWD/scripts" <<'PYIDROLLBACK'
import stat, sys
from pathlib import Path
import yaml
sys.excepthook = lambda *_: print('Rollback server-id edit failed; inspect privately before proceeding', file=sys.stderr)
sys.path.insert(0, sys.argv[1])
import gateway_config
path = Path('/etc/cliproxyapi/config.yaml')
metadata = lambda s: (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode), s.st_ino)
before = metadata(path.stat())
original = path.read_bytes()
gateway_config.write_same_inode(path, gateway_config.remove_server_id(original), original)
assert metadata(path.stat()) == before
c = yaml.safe_load(path.read_bytes())
assert 'server-id' not in c['server'] and c['server']['kv-store']['disabled'] is True
print('server-id removed; KV safeguard kept; owner/mode/inode unchanged')
PYIDROLLBACK
} || echo 'WARNING: server-id not removed; continuing rollback'
# If the edit above failed, keep going so 8.0.79 still comes back up; it runs with the key,
# but dashboard config writes fail until server-id is removed by hand.
sudo -n python3 - <<'PY'
from pathlib import Path
d = Path('/etc/systemd/system/cliproxyapi.service.d')
new, staged = d / 'zz-gateway-8.1.12.conf', d / 'zz-gateway-8.1.12.conf.staged'
old, parked = d / 'zz-gateway-8.0.79.conf', d / 'zz-gateway-8.0.79.conf.rollback-8.1.12'
if new.exists():
    assert not staged.exists()
    new.rename(staged)
if parked.exists():
    assert not old.exists()
    parked.rename(old)
assert old.exists() and not new.exists()
PY
sudo -n systemctl daemon-reload
if [ "$RESTART_GATEWAY" = yes ]; then
  sudo -n systemctl start cliproxyapi
fi
systemctl show cliproxyapi -p MainPID -p ExecStart -p ActiveState
python3 - <<'PY'
import time, urllib.error, urllib.request
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
deadline = time.monotonic() + 60
while True:
    try:
        client.open('http://127.0.0.1:8317/v0/management/config', timeout=5)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            break
    except OSError:
        pass
    if time.monotonic() >= deadline:
        raise SystemExit('Gateway management did not answer within 60 s')
    time.sleep(1)
PY
sudo -n systemctl start personal-codex-router-usage.service personal-codex-router-dashboard.service
```

If the rollback happened before the restart, the steps above leave 8.0.79 running and only
remove the preset id. That isn't strictly required, because a running 8.0.79 ignores the key
until a strict PATCH, but it keeps dashboard config writes working.

Then run the resume block. Repeat the dashboard, plugin, collection and access checks on
8.0.79, and tell the user whether the cutover succeeded or was rolled back.

- Claude credential files written by 8.1.12 keep extra `organization_type`/`rate_limit_tier` fields, which 8.0.79 ignores.
- Atomic auth writes need no reconciliation.
- If an unexpected `kv.db` exists, stop and inspect it privately.
- Always preserve `.codex-refresh` privately.

## Cleanup

- Started and stopped:
  - 4 live-shaped 8.1.12 probes, 3 live-shaped 8.0.79 probes and 2 API-key probes, on loopback ephemeral ports;
  - all harness gateways, mocks and native Codex clients;
  - transient unit `pcr-plugin-fa7e7c934c.service`, whose state directory was removed.
- No process from this task is still running; harness ports 18417/18419 are closed.
- Live PID 1261172, its drop-ins and the config are unchanged.
- The only additions outside the repo are `/opt/cliproxyapi/8.1.12/` and the ignored
  `zz-gateway-8.1.12.conf.staged`.
- Scratch `$E` keeps release metadata, probe and harness logs and JSON. Upstream source
  checkouts and the extracted archive were removed after assessment.
