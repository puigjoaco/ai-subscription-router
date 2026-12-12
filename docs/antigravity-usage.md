# Antigravity usage

The Overview's Antigravity card shows T3 Code's Antigravity limits: each model group's 5-hour and weekly windows (remaining percentage and reset), labelled as T3 labels them ("Gemini Models · 5-hour", "Claude and GPT models · Weekly").

## Source

Google's terms forbid using an Antigravity sign-in through third-party proxies, so the gateway holds no Antigravity login and never reads these limits. T3 Code signs its Antigravity agent in to Google directly, and the dashboard reads the limits the way T3 does: with Google's official CLI.

`scripts/collect-antigravity-usage.py` runs every ten minutes as the desktop user (`personal-codex-router-antigravity-usage.timer`, systemd `--user`):

1. It finds T3's managed CLI through `~/.t3/tools/antigravity-acp/linux-x64/active.json` and needs version 1.5.22 or newer for `usage`.
2. It copies T3's sign-in token (`~/.t3/userdata/providers/antigravity/<profile>/antigravity-acp/antigravity-oauth-token`) into a private home, `~/.local/state/personal-codex-router/antigravity-usage-home/.gemini/antigravity-cli/` (directories 0700, file 0600). T3's profile and token are never changed.
3. It runs `antigravity usage --json` there with a clean environment, closed stdin and a 30-second limit.
4. It publishes only group names, windows, used and remaining percentages, reset times, the measurement time, the CLI version and an error code to `/var/lib/personal-codex-router-watch/antigravity.json` (0640, readable by the dashboard). The token, email, project IDs and raw CLI output are never written or logged.

Without T3's sign-in token, or without a usable CLI, it makes no Google call; the card shows "Signed out in T3" or the CLI problem. A failed read keeps the last good reading, marked last known. A reading older than 25 minutes is stale. Hosts without T3's Antigravity get no card.

The card has no routing switch or account menu: it is not a gateway account.

Click **Refresh usage** beside the card's status for a fresh reading of all model groups.
As on the other cards, manual requests are limited to one per minute. A failed CLI read keeps
the last known limits marked stale. If signed out, sign in through T3 Code first.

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
the requests. To read once from the terminal, run
`systemctl --user start personal-codex-router-antigravity-usage.service`.
