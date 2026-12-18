# T3 providers for AI Subscription Router

For Codex search, follow [README steps 7 and 9](../README.md). Keep `supports_standalone_web_search=true` on the selected provider and verify `POST /v1/alpha/search`. Use the official direct connection for Antigravity.

T3 can run the official Codex and Claude Code agents against the same
CLIProxyAPI gateway. The agents retain their native installation and update
mechanisms. The gateway owns the upstream subscription sign-ins; each agent uses
a gateway client key to reach it. Antigravity is the exception: it signs in to
Google directly (see below).

This supplements [setup steps 5–9](../README.md#set-up-on-your-own-machine).
Keep existing provider instances and their homes when adding the gateway: those
homes contain login and session state. Configure providers on the environment
where the agents run. Loopback addresses below refer to that machine.

## Codex: preserve the instance and use an updateable CLI

An **Existing CLI** instance pointing inside a versioned T3-managed installation
can run successfully while leaving updates manual. Updating the T3 application
does not necessarily update that executable.

1. Inspect the existing instance's **Binary path**, **Home path** and launch
   arguments in **Settings → Providers**. Preserve its home, router configuration
   and existing environment variables.
2. Use an official Codex CLI installation. Follow the
   [official CLI installation guide](https://learn.chatgpt.com/docs/codex/cli).
   When using the standalone installer, retain the same Codex home so its package
   metadata and the instance's state use the intended location. If a valid native
   CLI is already installed, reuse it.
3. Point **Binary path** at its stable command, such as the absolute expansion of
   `~/.local/bin/codex`, rather than a file inside a particular release directory.
   Preserve the provider's existing ID and router settings from README step 7.
4. Check the CLI version and the update action T3 offers. A recognized standalone
   installation supports `codex update`; package-manager installations should
   use their owning package manager. Do not replace an installation with a
   wrapper just to make the version check pass.

This does not require another ChatGPT account or another T3 provider instance.
T3's managed **Connect with ChatGPT** setup is also supported by T3, but converting
an existing router instance into that setup is a separate authentication change.

## Claude Code

Keep its official CLI installation and the existing Claude config directory.
README step 9 lists the gateway environment variables, including the local
`ANTHROPIC_BASE_URL` and sensitive `ANTHROPIC_AUTH_TOKEN`. A native Claude Code
installation can be updated through T3 using `claude update`.

## Antigravity: official sign-in, not the gateway

Do not route Antigravity through CLIProxyAPI. Google's terms do not allow an
Antigravity sign-in to be used through third-party proxies, even for personal
use. On 2026-12-07 Google's replies to the gateway's Antigravity account
carried `safetySignals introspectionVerdicts=VIOLATIVE` hundreds of times. On
2026-12-08 Google then removed the Gemini 4 models (Neon, Carbon, Hydrogen)
from that sign-in, although the Ultra plan was still recognised. Proxied use
can escalate to suspension of the Google account itself.

T3's Antigravity provider already runs Google's official Antigravity CLI. Sign
it in with Google directly:

1. In **Settings → Providers**, enable Antigravity and install its official
   managed runtime. Leave **Binary path** empty so T3 keeps installation and
   updates.
2. Choose **Log in with Google** as the sign-in method and complete the browser
   sign-in with the subscription account.
3. Leave the API key empty and set none of `GOOGLE_GEMINI_BASE_URL`,
   `AGY_LLM_GATEWAY_*` or a loopback `NO_PROXY`. Gateway variables override the
   Google sign-in: the CLI log then reads `ChainedAuth: authenticated via
   gateway` with an empty email.
4. Check the newest log under the instance's `antigravity-acp/log/` for
   `OAuth: authenticated successfully as <account>`, then send a short Neon
   request and confirm the gateway logged nothing for it.

Do not add an Antigravity account to the gateway. The CLI picks its own model
list and thinking levels from the signed-in account.

## Updates and connection labels

Apply compatible provider updates in **Settings → Providers**. Antigravity uses
T3's managed updater; Codex and Claude use the updater T3 recognizes for their
installation. Updating T3 itself and updating provider CLIs are different
operations. No extra cron job, timer or update watcher is required by this guide.
Updating a client does not update CLIProxyAPI or the dashboard.

T3's authentication subtitles describe different things. Codex can show the
plan of a saved ChatGPT login even when requests use a custom endpoint. Claude
reports **Custom API endpoint** for the router URL. None of these labels
identifies which pooled account handled a particular request. Use the
router's account cards and request history for that information.

## Verification and limits

After configuration, check that each instance is ready and that the intended
models are available. Send a short request through each agent and confirm its
provider/account in the gateway's request history. Antigravity is checked as in
its section above, without the gateway.

The integration was checked with CLIProxyAPI 8.0.79, Codex 0.171.0, Claude Code
2.1.330 and T3 0.1.12-nightly.20261123.5151. The direct Antigravity sign-in was
checked on 2026-12-08 with Antigravity 1.5.25 and a Gemini 4 Neon Low request.
These observations describe a configured Linux installation, not an end-to-end
clean-machine installer test or a guarantee for future releases. No account
identifiers, credentials, logs or host settings are included here.

The **T3 Code server** light checks the local Linux process owner, process
name (`t3code` or `t3`) and loopback listener. An unrecognized process or
runtime reports **unknown**. This check covers only the local server.
The **Codex server** light checks the daemon used by Phone Remote and Mac
SSH separately.

By default the probe reads `~/.t3/userdata/server-runtime.json` under the
desktop user's home. If T3 stores its data elsewhere, set `T3CODE_HOME` to
the absolute path of the folder containing `userdata`. The system service
has its own environment. Run `sudo systemctl edit personal-codex-router-ops.service`
and add the following lines with your actual path.

```ini
[Service]
Environment="T3CODE_HOME=/path/to/t3-home"
```

The next timer run uses that folder. A relative path or missing runtime file
hides the T3 light even if the old folder still exists.

Sources:

- [T3 provider installation and updates](https://github.com/pingdotgg/t3code/blob/main/docs/user/install.md#providers)
- [T3 Antigravity setup and managed runtime](https://github.com/pingdotgg/t3code/blob/main/docs/user/providers-antigravity.md)
- [Antigravity CLI settings](https://antigravity.google/docs/settings?tab=cli)
- [CLIProxyAPI 8.0.79 configuration example](https://github.com/router-for-me/CLIProxyAPI/blob/v8.0.79/config.example.yaml)
