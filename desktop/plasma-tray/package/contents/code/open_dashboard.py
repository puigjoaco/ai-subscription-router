#!/usr/bin/python3
"""Toggle only the tray's dedicated Chrome window; nonzero exits are logged by the applet."""
from contextlib import contextmanager
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

DEFAULT_URL = 'http://127.0.0.1:8320'
HERE = Path(__file__).resolve().parent
# Written only into a profile directory this helper created; uninstall deletes nothing without it.
PROFILE_MARKER = '.router-personal-tray-profile'
_application = None
_LOOPBACK = re.compile(r'(https?)://(localhost|router\.localhost|127\.0\.0\.1)(?::(\d{1,5}))?/?', re.IGNORECASE | re.ASCII)


def normalize_url(value):
    """The same allowed dashboard hosts and root path as status.js, else None."""
    match = _LOOPBACK.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    port = None if match[3] is None else int(match[3])
    if port is not None and not 1 <= port <= 65535:
        return None
    return match[1].lower() + '://' + match[2].lower() + ('' if port is None else f':{port}')


def chrome_app_id(url):
    """Chrome's app id for --app=url in this dedicated profile's Default directory.

    Chrome names it "chrome-" + host + "_" + path + "-" + profile directory and replaces
    characters that are illegal in file names with "_" (shell_integration_linux.cc,
    GetXdgAppIdForWebApp). The port is not part of it: :8320 and :9000 share one id.
    """
    host = _LOOPBACK.fullmatch(normalize_url(url))[2]
    return re.sub(r'["*/:<>?\\|]', '_', f'chrome-{host}_/-Default')


def browser_arguments(profile, url=None, profile_directory='Default'):
    # Name the profile explicitly: account windows change Chrome's last-used
    # profile, and the dashboard window (KWin app id "...-Default") must stay in Default.
    return [f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check',
            '--disable-features=Translate', '--disable-notifications',
            f'--profile-directory={profile_directory}'] + ([f'--app={url}'] if url else [])


def pipe_browser_arguments(profile):
    return browser_arguments(profile) + ['--remote-debugging-pipe', '--no-startup-window',
                                         '--disable-blink-features=AutomationControlled']


def page_url_kind(url):
    """Dashboard origins allow paths; only other HTTP(S) pages leave this profile."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.port == 0:
            return 'ignored'
        origin = parsed.scheme + '://' + parsed.netloc
        return 'dashboard' if normalize_url(origin) else 'external'
    except (TypeError, ValueError):
        return 'ignored'


def devtools_messages(stream):
    """Drain NUL-framed messages, retaining partial reads until a frame or EOF."""
    pending = b''
    while chunk := stream.read1(65536):
        pending += chunk
        while b'\0' in pending:
            frame, pending = pending.split(b'\0', 1)
            try:
                message = json.loads(frame)
            except (ValueError, UnicodeError):
                print('Se ignoró un mensaje DevTools inválido', file=sys.stderr)
                continue
            if isinstance(message, dict):
                yield message


def open_page_marker(url):
    """An exact local root marker, never a fragment added to an OAuth URL."""
    try:
        parsed = urlsplit(url)
        if (not normalize_url(parsed.scheme + '://' + parsed.netloc) or
                parsed.path != '/' or parsed.query or not parsed.fragment.startswith('router-open=')):
            return None
        encoded = parsed.fragment[len('router-open='):]
        if len(encoded) > 16384 or not re.fullmatch(r'[A-Za-z0-9_-]+', encoded):
            return None
        data = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
        if not isinstance(data, dict) or set(data) != {'profile', 'url'}:
            return None
        profile, target = data['profile'], data['url']
        if not isinstance(profile, str) or not (profile == 'new' or re.fullmatch(r'[a-f0-9]{64}', profile)):
            return None
        # Preserve the original URL byte-for-byte, including legitimate provider fragments.
        if not isinstance(target, str) or any(ord(c) <= 32 or ord(c) == 127 for c in target):
            return None
        target.encode()  # Unpaired surrogates cannot reach argv; UnicodeError rejects them.
        external = urlsplit(target)
        if (page_url_kind(target) != 'external' or external.username is not None or
                external.password is not None or '\\' in target):
            return None
        return data
    except (TypeError, ValueError, UnicodeError):
        return None


class ExternalPages:
    def __init__(self, send, browser, profile):
        self.send, self.browser, self.profile = send, browser, profile
        self.dashboard_targets = set()
        self.handled_targets = set()
        self.openers = []
        self.pending = {}
        self.contexts = {}

    def request(self, method, params, action):
        self.pending[self.send(method, params)] = action

    def handle(self, message):
        self.openers = [process for process in self.openers if process.poll() is None]
        if 'id' in message:
            action = self.pending.pop(message['id'], None)
            if not action:
                return
            kind, marker, value = action
            result = message.get('result', {})
            if kind == 'context':
                context = result.get('browserContextId')
                if context:
                    self.contexts[context] = set()
                    self.request('Target.createTarget', {'url': value, 'newWindow': True,
                                 'browserContextId': context}, ('target', marker, context))
            elif kind == 'target':
                target = result.get('targetId')
                if target:
                    self.contexts[value].add(target)
                    self.send('Target.closeTarget', {'targetId': marker})
                else:
                    self.contexts.pop(value, None)
                    self.send('Target.disposeBrowserContext', {'browserContextId': value})
            return
        method, params = message.get('method'), message.get('params', {})
        if method == 'Target.targetDestroyed':
            target = params.get('targetId')
            self.dashboard_targets.discard(target)
            self.handled_targets.discard(target)
            for context, targets in list(self.contexts.items()):
                if target in targets:
                    targets.remove(target)
                    if not targets:
                        del self.contexts[context]
                        self.send('Target.disposeBrowserContext', {'browserContextId': context})
            return
        if method not in ('Target.targetCreated', 'Target.targetInfoChanged'):
            return
        info = params.get('targetInfo', {})
        target = info.get('targetId')
        if info.get('type') != 'page' or not target:
            return
        context = info.get('browserContextId')
        if context in self.contexts:
            self.contexts[context].add(target)
        # Only fresh marker popups may be closed; existing dashboard targets remain protected.
        if target in self.dashboard_targets or target in self.handled_targets:
            return
        marker = open_page_marker(info.get('url', ''))
        if marker is None:
            if page_url_kind(info.get('url', '')) == 'dashboard':
                self.dashboard_targets.add(target)
            return
        self.handled_targets.add(target)
        if marker['profile'] == 'new':
            self.request('Target.createBrowserContext', {'disposeOnDetach': True},
                         ('context', target, marker['url']))
            return
        try:
            process = subprocess.Popen([self.browser] + browser_arguments(
                                           self.profile, profile_directory='Router-' + marker['profile']) +
                                       ['--new-window', marker['url']], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
        except OSError as error:
            print(f'No se pudo abrir el enlace en el perfil de la cuenta: {error}', file=sys.stderr)
            return  # Leave the marker open for the frontend's plain-URL fallback.
        self.openers.append(process)
        self.send('Target.closeTarget', {'targetId': target})


def supervise_browser(child, browser, profile):
    sequence = 0
    writable = True

    def send(method, params):
        nonlocal sequence, writable
        if not writable:
            return
        sequence += 1
        try:
            child.stdin.write(json.dumps({'id': sequence, 'method': method, 'params': params}).encode() + b'\0')
            child.stdin.flush()
        except BrokenPipeError:
            # Keep draining stdout even if Chrome has stopped accepting commands.
            writable = False
        return sequence

    try:
        send('Target.setDiscoverTargets', {'discover': True})
        external = ExternalPages(send, browser, profile)
        for message in devtools_messages(child.stdout):
            external.handle(message)
        if child.wait() != 0:
            raise RuntimeError('El navegador en segundo plano terminó con un error')
    finally:
        try:
            child.stdin.close()
        except BrokenPipeError:
            pass
        child.stdout.close()


def browser_pid(profile):
    """Chrome's singleton lock names its browser PID; verify its actual profile."""
    try:
        pid = int((profile / 'SingletonLock').readlink().name.rsplit('-', 1)[1])
        args = Path(f'/proc/{pid}/cmdline').read_bytes().decode().split('\0')
        for arg in args:
            if arg.startswith('--user-data-dir=') and Path(arg.split('=', 1)[1]).resolve() == profile.resolve():
                return pid
        # Chrome on this host rewrites argv into one unquoted process-title
        # string. Match our exact profile argument and the next flag, including
        # path spaces, for both app and windowless launches.
        if len(args) == 2 and args[-1] == '' and (' --user-data-dir=' + str(profile) + ' --no-first-run ') in args[0]:
            return pid
    except (OSError, ValueError, IndexError, UnicodeError):
        pass
    return None


class WindowNeverAppeared(RuntimeError):
    """The browser was asked to open the dashboard and KWin never saw the window."""


def control_window(pid, profile, wait, url, launch=None, toggle=True, alive=None):
    # Optional at runtime: missing QtDBus fails the click with a logged error.
    from PyQt6.QtCore import QCoreApplication, QEventLoop, QObject, QTimer, pyqtClassInfo, pyqtSlot
    from PyQt6.QtDBus import QDBus, QDBusConnection, QDBusMessage

    global _application
    _application = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    bus = QDBusConnection.sessionBus()
    loop = QEventLoop()

    @pyqtClassInfo('D-Bus Interface', 'org.kde.routerpersonal.Activation')
    class Reply(QObject):
        result = None
        error = None
        launched = False

        @pyqtSlot(str, str)
        def finished(self, result, window_id):
            if result == 'ready' and launch is not None:
                try:
                    launch()
                except Exception as error:
                    self.error = error
                    self.result = 'failed'
                    loop.quit()
                    return
                self.launched = True
                # 'ready' means nothing is closing, so an exited browser can only be
                # a failed opening. A closing browser exits before its 'closed' reply.
                if alive is not None:
                    monitor.start(50)
                return
            self.result = result
            print(f'{result}: pid={pid}, window={window_id}', flush=True)
            loop.quit()

    receiver = Reply()
    service = f'org.kde.routerpersonal.Open.p{os.getpid()}'
    if not bus.registerService(service):
        raise RuntimeError('No se pudo registrar el servicio de activación')
    if not bus.registerObject('/Activation', receiver, QDBusConnection.RegisterOption.ExportAllSlots):
        bus.unregisterService(service)
        raise RuntimeError('No se pudo registrar la respuesta de activación')

    def call(path, interface, method, arguments):
        message = QDBusMessage.createMethodCall('org.kde.KWin', path, interface, method)
        message.setArguments(arguments)
        reply = bus.call(message, QDBus.CallMode.Block, 2000)
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            raise RuntimeError(reply.errorMessage())
        return reply.arguments()

    name = 'router-personal-tray-' + hashlib.sha256(str(profile).encode()).hexdigest()[:12]
    scripting = 'org.kde.kwin.Scripting'
    timeout_ms = 8000 if wait else 2000
    source = ('var expectedPid = ' + str(pid) + ';\nvar expiresAt = ' +
              str(int(time.time() * 1000) + timeout_ms) + ';\nvar callbackService = ' +
              json.dumps(service) + ';\nvar waitForWindow = ' + json.dumps(wait) + ';\n' +
              'var expectedClass = ' + json.dumps(chrome_app_id(url)) + ';\n' +
              'var toggleExisting = ' + json.dumps(toggle) + ';\n' +
              (HERE / 'activate.js').read_text())
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    # A browser that exits cannot produce a KWin window. Do not hold the click
    # guard for the full activation timeout before the caller can retry it.
    monitor = QTimer()
    def check_browser():
        if alive is not None and not alive():
            receiver.error = RuntimeError('El navegador del panel se cerró durante la activación')
            loop.quit()
    monitor.timeout.connect(check_browser)
    try:
        # Also dispose of a script left behind by a previous helper/session crash.
        call('/Scripting', scripting, 'unloadScript', [name])
        with tempfile.TemporaryDirectory(prefix='router-personal-activation-') as temporary:
            path = Path(temporary) / 'activate.js'
            path.write_text(source)
            script_id = call('/Scripting', scripting, 'loadScript', [str(path), name])[0]
            if script_id < 0:
                raise RuntimeError('KWin no pudo cargar el activador')
            call(f'/Scripting/Script{script_id}', 'org.kde.kwin.Script', 'run', [])
            if receiver.result is None:
                timer.start(timeout_ms)
                loop.exec()
    finally:
        monitor.stop()
        timer.stop()
        try:
            call('/Scripting', scripting, 'unloadScript', [name])
        finally:
            bus.unregisterObject('/Activation')
            bus.unregisterService(service)
    if receiver.error is not None:
        raise receiver.error
    if receiver.result is None:
        if receiver.launched:
            raise WindowNeverAppeared('KWin no confirmó la activación a tiempo')
        raise RuntimeError('KWin no confirmó la activación a tiempo')
    return receiver.result


def browser_context():
    browser = next((path for name in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser')
                    if (path := shutil.which(name))), None)
    if browser is None:
        raise RuntimeError('No se encontró Chrome o Chromium')
    data_home = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share'))
    directory = data_home / 'router-personal-tray'
    if directory.is_symlink() or (directory / 'browser').is_symlink():
        raise RuntimeError('El perfil del panel no puede ser un enlace simbólico')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile = (directory / 'browser').resolve()
    return browser, directory, profile


def ensure_profile(profile):
    """Create the dedicated profile and mark it as ours; an existing directory is left unmarked."""
    try:
        profile.mkdir(mode=0o700)
    except FileExistsError:
        return
    (profile / PROFILE_MARKER).write_text('Created by Router personal. Its uninstaller may delete this directory.\n')


@contextmanager
def profile_lock(directory):
    # Serialize requests, including rapid clicks during browser startup.
    with (directory / 'open.lock').open('a') as lock:
        # Longer than one click's worst case: an 8 s activation, stopping a wedged
        # browser (up to 5 s) and the 8 s retry.
        end = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise RuntimeError('Otra apertura del panel no terminó a tiempo')
                time.sleep(0.05)
        yield


def warm_browser():
    """Keep Chrome windowless using private pipes, never a TCP debugging port.

    Background mode alone creates a tray icon. With it disabled, Chrome's
    DevTools pipe owns the keepalive and routes marked account links internally.
    systemd stops this supervisor and its dedicated browser together at logout.
    """
    browser, directory, profile = browser_context()
    while browser_pid(profile) is not None:
        time.sleep(0.2)
    with profile_lock(directory):
        if browser_pid(profile) is not None:
            raise RuntimeError('El navegador se inició mientras se preparaba el servicio')
        ensure_profile(profile)
        state = profile / 'Local State'
        preferences = json.loads(state.read_text()) if state.exists() else {}
        preferences.setdefault('background_mode', {})['enabled'] = False
        # Chrome is stopped and the launcher lock is held. Replace atomically;
        # never write preferences while this profile's browser is running.
        fd, temporary = tempfile.mkstemp(prefix='.local-state-', dir=profile)
        try:
            with os.fdopen(fd, 'w') as output:
                json.dump(preferences, output)
            os.replace(temporary, state)
        finally:
            Path(temporary).unlink(missing_ok=True)
        child = subprocess.Popen(['/usr/bin/python3', str(HERE / 'open_dashboard.py'),
                                  '--pipe-browser', browser, str(profile)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 8
            while browser_pid(profile) != child.pid:
                if child.poll() is not None or time.monotonic() > end:
                    raise RuntimeError('Chrome no pudo iniciar sin ventanas')
                time.sleep(0.02)
        except BaseException:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            child.stdin.close()
            child.stdout.close()
            raise
    supervise_browser(child, browser, profile)


def running(pid):
    """True while the process exists and is not a zombie waiting to be reaped."""
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except (OSError, IndexError):
        return False


def stop_browser(profile, pid):
    """Stop this profile's browser; return True once it is gone."""
    for sig, seconds in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
        if browser_pid(profile) != pid:
            return not running(pid)
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        end = time.monotonic() + seconds
        while running(pid) and time.monotonic() < end:
            time.sleep(0.05)
        if not running(pid):
            return True
    return False


def toggle_window(browser, profile, url, pid, toggle=True):
    """One attempt: (KWin result, callable telling whether its browser still runs).

    With toggle=False an existing dedicated window is activated, never closed.
    """
    if pid is not None:
        def launch():
            subprocess.Popen([browser] + browser_arguments(profile, url), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        alive = lambda: Path(f'/proc/{pid}').exists()  # noqa: E731
        try:
            return control_window(pid, profile, True, url, launch, toggle, alive=alive), alive
        except RuntimeError:
            if alive():
                raise
            return None, alive
    # Gate exec until KWin is listening, so skipTaskbar/skipSwitcher are
    # applied at window creation, before any attention request can flash.
    read_fd, write_fd = os.pipe()
    child = None
    try:
        child = subprocess.Popen(['/usr/bin/python3', str(HERE / 'open_dashboard.py'),
                                  '--launch-browser', str(read_fd), browser, str(profile), url],
                                 pass_fds=(read_fd,), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        os.close(read_fd)
        read_fd = None
        alive = lambda: child.poll() is None  # noqa: E731
        return control_window(child.pid, profile, True, url, lambda: os.write(write_fd, b'1'),
                              toggle, alive=alive), alive
    except RuntimeError:
        if child is None or child.poll() is None:
            raise
        return None, lambda: False
    finally:
        if read_fd is not None:
            os.close(read_fd)
        os.close(write_fd)


def open_dashboard(url=DEFAULT_URL):
    if normalize_url(url) is None:
        raise RuntimeError('La dirección del panel no es local')
    url = normalize_url(url)
    browser, directory, profile = browser_context()
    # Serialize requests, including rapid clicks during browser startup.
    with profile_lock(directory):
        ensure_profile(profile)
        for attempt in (1, 2):
            pid = browser_pid(profile)
            try:
                # A retry keeps the opening intent: a launch that outlived the dead
                # browser may already have opened a replacement, which must stay open.
                result, browser_alive = toggle_window(browser, profile, url, pid, attempt == 1)
                failure = None
            except RuntimeError as error:
                result, browser_alive, failure = None, None, error
                # A running browser that never shows the window it was asked for is
                # wedged (seen after days of uptime on a laptop) and would fail every
                # click. Restart it once; the retry opens with a fresh browser.
                if (isinstance(error, WindowNeverAppeared) and attempt == 1 and pid is not None
                        and stop_browser(profile, pid)):
                    print('El navegador del panel no respondió; se reinicia', file=sys.stderr)
                    continue
            # Chrome on Wayland can exit mid-click after a protocol error. Retry
            # once with a fresh browser; a live but slow browser is never doubled.
            if (result in ('activated', 'closed') or attempt == 2 or
                    browser_alive is None or browser_alive()):
                break
            print('El navegador del panel se cerró durante el clic; se reintenta', file=sys.stderr)
        if failure is not None:
            raise failure
        if result == 'closed' and pid is not None:
            try:
                warm = b'--remote-debugging-pipe' in Path(f'/proc/{pid}/cmdline').read_bytes()
            except OSError:
                warm = False
            if not warm:
                # A fallback cold browser exits on close; let its singleton go
                # before accepting the next click. The warm path never waits.
                end = time.monotonic() + 1
                while browser_pid(profile) == pid and time.monotonic() < end:
                    time.sleep(0.02)
        if result not in ('activated', 'closed'):
            raise RuntimeError('No se pudo abrir y activar la ventana del panel')


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--pipe-browser':
        # This exec child receives two anonymous pipes from the supervisor.
        os.dup2(0, 3, inheritable=True)
        os.dup2(1, 4, inheritable=True)
        os.execv(sys.argv[2], [sys.argv[2]] + pipe_browser_arguments(Path(sys.argv[3])))
    if len(sys.argv) == 6 and sys.argv[1] == '--launch-browser':
        fd = int(sys.argv[2])
        ready = os.read(fd, 1) == b'1'
        os.close(fd)
        if not ready:
            sys.exit(1)
        os.execv(sys.argv[3], [sys.argv[3]] + browser_arguments(Path(sys.argv[4]), sys.argv[5]))
    try:
        if sys.argv[1:] == ['--warm-browser']:
            warm_browser()
        # The applet appends "--request N" so every click is a distinct command.
        elif len(sys.argv) in (3, 5) and sys.argv[1] == '--url' and sys.argv[3:4] in ([], ['--request']):
            open_dashboard(sys.argv[2])
        else:
            open_dashboard()
    except Exception as error:
        print(str(error), file=sys.stderr)
        # The applet logs a nonzero exit; it never opens the ordinary browser.
        sys.exit(1)
