# Router personal · Plasma 6

A read-only tray widget for the local account router. Left click opens the
dashboard (`http://127.0.0.1:8320` by default) in its own **Personal Router**
window; hover shows its health. The context menu can open the dashboard, copy
its address. Middle click does nothing. It polls `/api/health` every 30 seconds with a five-second timeout and
never sends notifications or changes router settings.

From the desktop user's Plasma 6 session, without sudo:

```sh
python3 desktop/plasma-tray/install.py
```

The installer uses `kpackagetool6` and Plasma's live scripting API to enable the
applet and keep it visible in the system tray. It preserves other tray items.
It backs up `~/.config/plasma-org.kde.plasma.desktop-appletsrc` before changes to
`~/.local/state/router-personal-tray/plasma-backup/`. A new installation loads
immediately. Run the same command after updating the package: an upgrade restarts
`plasma-plasmashell.service` (the panel blinks for a few seconds), because a
package replaced under a running Plasma can keep the old applet or stop reacting
to clicks. Without a systemd-managed Plasma, log out and back in after upgrading.

Close the dashboard before installing or updating. The installer also enables and
starts `router-personal-browser.service` in the current user's systemd instance.
It starts at graphical login and stops with the graphical session. The unit is written to
`$XDG_CONFIG_HOME/systemd/user/router-personal-browser.service` (normally
`~/.config/systemd/user/router-personal-browser.service`).

The window uses Chrome/Chromium app mode and a dedicated profile under
`$XDG_DATA_HOME/router-personal-tray/browser` (normally
`~/.local/share/router-personal-tray/browser`). The tray icon toggles the window:
if closed, it opens in front; if already open (even behind another window or
minimized), it really closes. The context action **Abrir panel del router** /
**Open router dashboard** uses the same toggle. Concurrent requests are serialized to avoid duplicate windows.

The service keeps only this dedicated browser warm, with **no windows** while
idle. Closing the dashboard destroys its window; the browser process stays ready
for the next click. It does not minimize or hide an existing window. The helper
sets `background_mode.enabled=false` atomically in this profile's `Local State`
while Chrome is stopped, which prevents Chrome's background tray icon. A private
`--remote-debugging-pipe` keeps the process alive with `--no-startup-window`;
there is no debugging TCP port, extension, extra tray item, or idle notification.
Account billing and sign-in links open ordinary Chrome windows in persistent,
separate account profiles inside the panel's own user-data directory. Sign in
once in each account's window; its cookies are remembered independently. Adding
a new account opens a clean temporary context, discarded after its last tab is
closed. Generic links (such as provider status) use the panel's default profile.
No links are handed to the user's normal browser.

The supervisor uses only browser-level target commands. Ordinary clicks carry
an opaque SHA-256 account marker in a temporary dashboard-origin popup; the
original external URL is passed unchanged to Chrome, including OAuth callbacks.
The popup closes after routing. Existing dashboard targets are always protected.
Copy-link, middle-click and modified clicks retain the plain external link and
use the current panel profile. If the warm supervisor is unavailable, an ordinary
click falls back to that same profile after two seconds; per-account isolation
requires the warm service. The warm instance disables Blink's
`AutomationControlled` feature so its private debugging pipe does not advertise
`navigator.webdriver`. `--disable-features=Translate` and
`--disable-notifications` apply only to this dedicated instance.

If the service is unavailable, the helper still supports cold app-window launches.
If a dedicated browser is already running when the service starts, the service
waits for it to exit before preparing the warm instance. Warming uses memory
throughout the graphical session; stop it with
`systemctl --user stop router-personal-browser.service` when needed. The next
tray click then uses a cold start. Uninstall disables/stops the service and
removes its unit before deleting the dedicated profile.

The dashboard window is hidden from the taskbar and Alt+Tab. The installer adds
KWin's **Remember** rules for size and maximization: the first opening is a normal,
non-maximized window at 90% of the current screen's available width and height,
leaving a visible margin. The installer queries KWin's logical workarea, respecting
panels and display scaling, with Qt's available geometry as fallback. If neither
can be queried, it uses a conservative 1152 × 720 logical size. Resize or maximize
it normally; KWin remembers that choice across closes within the running session.
The installer preserves saved normal sizes that fit inside the workarea, and
clears the previous installer's maximized default on upgrade.
KWin 6.6.7 was observed to retain these choices only within the running session;
after a new session or rule reload it may return to the normal initial size.
No size or position is forced, and ordinary Chrome windows are unaffected. The installer also adds
one KWin window rule, `router-personal-dashboard`, that matches only the exact
app id of the dashboard window, `chrome-127.0.0.1__-Default` for the default
address; KWin applies it before the task manager sees the window, so it never
flashes there. `--uninstall` removes the rule. Chrome builds that id from the
address's host and path and this profile's `Default` directory, not from the
port (`chrome-` + host + `_/` + `-Default`, with `/`, `:` and other characters
that are invalid in file names replaced by `_`): a dashboard on another port
needs no new rule. After setting another host in the widget (`localhost` or
`router.localhost`), run the installer again with that address, for example
`python3 desktop/plasma-tray/install.py --url http://localhost:8320`; the KWin
script below follows the widget's address on every toggle either way. A
short-lived KWin script also sets `skipTaskbar` and `skipSwitcher`, clears
attention, and activates the window. The script matches both the app id and the
verified browser PID for this profile; neither selects normal Chrome windows.
It stops responding after eight seconds even if its helper crashes, and is
unloaded after each use. Each toggle loads the script once. If no window exists, the script asks the helper
to launch one while it remains subscribed. Browser startup waits until the script is listening,
so the window is hidden before activation. No application launcher is installed:
the tray icon is the entry point.

Activation needs `/usr/bin/python3` with PyQt6 QtDBus (`python3-pyqt6` on Kubuntu).
The applet never opens the dashboard in the default browser: if Chrome is
missing or window control fails, it logs the helper's error to the Plasma
journal. If the windowless browser exits mid-click (Chrome on Wayland can quit
after a protocol error), the helper retries once with a fresh browser, and the
user service always restarts it. Normal Chrome's profile and focus policy are
unchanged. The helper creates the dedicated profile directory itself and marks
it with `.router-personal-tray-profile`. Uninstall deletes the profile only with
that marker, never through a symbolic link, and only after the service has
stopped; otherwise it keeps the directory and prints its path. A profile created
before the marker existed is kept; delete it by hand if wanted. Close the
dashboard window before uninstalling.

To remove it:

```sh
python3 desktop/plasma-tray/install.py --uninstall
```

Uninstall continues when no system tray, Plasma session or KDE tool is left: it
removes what it can (tray entry, window rule, service, package, marked profile)
and then reports anything it could not clean up.

## Settings

**Configure Router personal…** in the context menu sets the dashboard address,
for a dashboard started with another `--port`. Only `http` or `https` addresses
on this computer (`localhost`, `router.localhost` or `127.0.0.1`) at the root path are
accepted; until the field holds one, the widget keeps using
`http://127.0.0.1:8320` and the page says so. The address is used for polling,
copying and the dashboard window. Changing it checks the new address
immediately.

The widget speaks Spanish when the system language is Spanish and English
otherwise; a `language` value (`es` or `en`) in the widget's configuration
overrides that. The installer's
messages follow `LC_ALL`, `LC_MESSAGES` or `LANG` the same way.

The icon follows Plasma's text colour with the approved 16/22 px symbolic mark.
Orange means attention, red means no response, and a dim mark means checking.
The applet always reports Plasma's `Active` status and the installer pins it as
shown, so it stays next to the clock. It does not use `NeedsAttention`, which
would make Plasma pulse the icon; the badge colour alone signals a problem.

The shared state mapping and both languages are in
`package/contents/code/status.js`; verify with:

```sh
node tests/test_plasma_tray.cjs
node --check desktop/plasma-tray/package/contents/code/status.js
node --check desktop/plasma-tray/package/contents/code/activate.js
python3 -m unittest tests.test_plasma_tray_launcher
```

A bounded live check on Chrome 158 / Plasma 6.6 measured approximately 1.0–1.15 s
for a cold helper invocation to KWin activation, versus 396 ms with the warm
instance. Closing took 77 ms and the same browser PID remained alive with zero
windows and no new StatusNotifier item. These timings use direct helper
invocations as the tray-click proxy; no desktop input was injected. About 918 ms
of the baseline was Chrome launch to activation; Qt import was 21 ms, KWin
load/run about 7 ms, and uncontended locking under 1 ms. Navigation load was
90 ms cold / 70 ms warm; the local HTTP response alone was under 1 ms. Results
vary with session load and browser version. The warm lifecycle was tested directly;
installation and the actual systemd login/logout lifecycle were not executed in
that check.

The widget ignores the API's overall `ok` and local-app `codex` health fields.
Weekly-limited accounts are informational when another account of the provider
works. Gateway startup with unknown status and empty accounts is treated as
checking for up to three minutes. Two consecutive failed dashboard reads mean
no response. Unknown status lasting over three minutes means attention.

`/api/health` provides account status but neither reset times nor which
allowance window is exhausted, so the tooltip shows only how many accounts are
at their limit.
