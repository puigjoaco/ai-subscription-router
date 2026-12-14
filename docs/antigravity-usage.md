# Antigravity usage

The Overview's Antigravity card shows T3 Code's Antigravity limits: each model group's 5-hour and weekly windows (remaining percentage and reset), labelled as T3 labels them ("Gemini Models · 5-hour", "Claude and GPT models · Weekly").

## Source

Google's terms forbid using an Antigravity sign-in through third-party proxies, so the gateway holds no Antigravity login and never reads these limits. T3 Code signs its Antigravity agent in to Google directly, and the dashboard reads the limits the way T3 does: with Google's official CLI.

The desktop user's `personal-codex-router-antigravity-usage.timer` starts
`scripts/collect-antigravity-usage.py` every minute to check whether a read is
due. The usual interval between CLI calls is ten minutes. A fresh successful
reading schedules one earlier check when a reported reset passes. If the CLI
fails or still reports the expired window, the next regular read checks again.
Only a new measurement can confirm a refill. The conversation databases keep
their separate ten-minute interval.

The paths below use T3's default home, `~/.t3`. If T3 stores its data elsewhere,
set the same absolute path with
`systemctl --user edit personal-codex-router-antigravity-usage.service` on that machine.
The collector uses that directory for the CLI, profiles and request history.

```ini
[Service]
Environment="T3CODE_HOME=/absolute/path/to/t3-home"
```

1. It finds T3's managed CLI through `~/.t3/tools/antigravity-acp/linux-x64/active.json` and needs version 1.5.22 or newer for `usage`.
2. It copies T3's sign-in token (`~/.t3/userdata/providers/antigravity/<profile>/antigravity-acp/antigravity-oauth-token`) into a private home, `~/.local/state/personal-codex-router/antigravity-usage-home/.gemini/antigravity-cli/` (directories 0700, file 0600). T3's profile and token are never changed.
3. It runs `antigravity usage --json` there with a clean environment, closed stdin and a 30-second limit.
4. It publishes group names, windows, used and remaining percentages, reset times, measurement and attempt times, the CLI version and an error code to `/var/lib/personal-codex-router-watch/antigravity.json` (0640, readable by the dashboard). The snapshot also holds a directory fingerprint and a random identifier for the current profile. Only the random identifier reaches the overview as `quota_profile`. The token, email, project IDs and raw CLI output stay out of the snapshot and logs.

Without T3's sign-in token or a usable CLI, it makes no Google call. The card shows "Signed out in T3" or the CLI problem. A failed read keeps the last good reading for the same profile, marked last known. A reading older than 25 minutes is stale. An observed sign-out or profile change clears the old readings and starts a separate chart on the next read. If T3's Antigravity profiles directory disappears, the collector removes its usage snapshot and the card disappears.

The card has no routing switch or account menu: it is not a gateway account.

The large percentage shows Gemini's weekly balance. **Weekly reset** counts down
to the time the CLI reports for that window. **Updated** shows the age of
the last reading. As in T3, a full window with no description and a deadline
one full period from the request (within a minute) has no fixed reset to show.
Either empty window can
block use. The card names the limit and its reset time when known. A fresh
reading below 10% on either limit triggers one low-quota notice. At zero,
**Notify when available** requests a desktop alert for this computer. Both
windows of the same group must have quota in a later reading. Use
the same switch to cancel the alert. Desktop delivery uses the existing router
notification service.

The collector hashes the profile directory identity together with the account
identifier in T3's sign-in metadata. Renewing a token for the same account
preserves the chart and pending alert. If that identifier is unavailable,
changing the file starts a separate history. A new profile is checked as soon
as the one-minute minimum allows. If an older installation has a gateway
account, its controls remain accessible under the same provider. When T3
is signed out, only the existing gateway account appears in that case.

Click **Refresh usage** beside the card's status for a fresh reading of all model groups.
A queued socket request bypasses the ten-minute interval. Manual, scheduled and
reset checks share a one-minute minimum between attempts. If signed out, sign in
through T3 Code first.

## Requests

Since 2026-12-08 09:25:47 UTC (the last call through the gateway) T3's Gemini calls go straight to Google, so the gateway no longer records them. The same timer also reads the CLI's conversation databases (`<profile>/antigravity-acp/conversations/*.db`, read-only) and publishes each model call from the last seven days to `/var/lib/personal-codex-router-watch/antigravity-requests.json` (0640): time, model, request id, latency and token counts only, never prompt or response text. `collect-usage.py` (every 15 seconds, as the gateway user) spools each call once, named by its request id, through its usual spool and hourly rollup, so re-reading the file adds nothing. The requests table shows them as Antigravity, account T3 Code.

The fields were checked against the 1,341 calls the gateway recorded before the cutover. Each matched on tokens, latency (within 0.15 s) and start time:

- `gen_metadata` field 1.4 holds usage: 2 = uncached input, 5 = cache read, 3 = output including thinking, 9 = thinking, 10 = visible output. The gateway's input counts cached tokens (2 + 5), its output excludes thinking (10) and Gemini reports no cache writes (0).
- Latency is fields 1.11 + 1.12 (the time to the first token, then the stream).
- The start time is field 1 of the first response step (`steps`, type 15) listed in field 2.
- The model is field 1.19 plus the level in the display name (1.21): "Gemini 4 Neon (XHigh)" becomes `gemini-4-neon-xhigh`, as the gateway named it. Gemini 4 Hydrogen was the exception: the gateway called it xhigh while the CLI showed Low.

Only calls that returned a response are imported. Failed or cancelled calls carry no usage, no model and no step to time them, so they are skipped; so are the few completed calls whose response step is gone.

## Deploy

`--claude-watch-only` and full installs enable the timer and the matching user socket
`personal-codex-router-antigravity-usage.socket`. The socket in the watch directory
lets the dashboard start the same collector as the timer without access to T3 credentials.
The connection carries no commands or data. The dashboard checks for a new measurement
when systemd closes the connection. Older installs without the socket retain automatic
updates and hide the button. Only a full install ships `collect-usage.py`, which imports
the requests. Starting the service from the terminal checks the same schedule
as the timer. Use **Refresh usage** for an early reading.
