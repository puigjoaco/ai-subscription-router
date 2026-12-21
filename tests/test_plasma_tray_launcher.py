"""Focused launcher/profile and installer checks, without touching the desktop."""
import base64
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = load('launcher', 'desktop/plasma-tray/package/contents/code/open_dashboard.py')
installer = load('installer', 'desktop/plasma-tray/install.py')


class LauncherTests(unittest.TestCase):
    def test_singleton_pid_requires_the_exact_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / 'browser'
            profile.mkdir()
            (profile / 'SingletonLock').symlink_to('host-1234')
            with patch.object(Path, 'read_bytes', return_value=f'chrome\0--user-data-dir={profile}\0'.encode()):
                self.assertEqual(launcher.browser_pid(profile), 1234)
            with patch.object(Path, 'read_bytes', return_value=b'chrome\0--user-data-dir=/some/other/profile\0'):
                self.assertIsNone(launcher.browser_pid(profile))
            flattened = '/opt/google/chrome/chrome ' + ' '.join(launcher.browser_arguments(profile)) + '\0'
            with patch.object(Path, 'read_bytes', return_value=flattened.encode()):
                self.assertEqual(launcher.browser_pid(profile), 1234)
            with patch.object(Path, 'read_bytes', return_value=flattened.replace(str(profile), str(profile) + '-other').encode()):
                self.assertIsNone(launcher.browser_pid(profile))
            (profile / 'SingletonLock').unlink()
            self.assertIsNone(launcher.browser_pid(profile))

    def test_windowless_pid_and_extra_flags_still_require_exact_profile(self):
        with tempfile.TemporaryDirectory(prefix='router tray ') as temp:
            profile = Path(temp) / 'browser'
            profile.mkdir()
            (profile / 'SingletonLock').symlink_to('host-1234')
            common = launcher.browser_arguments(profile)
            flattened = '/opt/google/chrome/chrome ' + ' '.join(common + [
                '--remote-debugging-pipe', '--no-startup-window']) + '\0'
            with patch.object(Path, 'read_bytes', return_value=flattened.encode()):
                self.assertEqual(launcher.browser_pid(profile), 1234)
            with patch.object(Path, 'read_bytes', return_value=flattened.replace(str(profile), str(profile) + '-other').encode()):
                self.assertIsNone(launcher.browser_pid(profile))

    def test_warm_toggle_closes_without_launching_or_loading_a_second_script(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, directory / 'browser')), patch.object(
                launcher, 'browser_pid', side_effect=[1234, None]), patch.object(
                launcher, 'control_window', return_value='closed') as control, patch.object(
                launcher.subprocess, 'Popen') as launch:
                launcher.open_dashboard()
                self.assertEqual(control.call_count, 1)
                self.assertTrue(control.call_args.args[2])
                launch.assert_not_called()

    def test_browser_that_dies_mid_click_is_retried_once_with_a_fresh_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            calls = []

            def toggle(browser, profile, url, pid, toggle):
                calls.append((pid, toggle))
                return ('activated', lambda: True) if pid is None else (None, lambda: False)
            with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, directory / 'browser')), patch.object(
                launcher, 'browser_pid', side_effect=[1234, None]), patch.object(launcher, 'toggle_window', side_effect=toggle):
                launcher.open_dashboard()
            self.assertEqual(calls, [(1234, True), (None, False)], 'the retry must open, never close')

    def test_wedged_browser_is_restarted_once_and_the_retry_opens(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            calls = []

            def toggle(browser, profile, url, pid, toggle):
                calls.append((pid, toggle))
                if pid == 1234:
                    raise launcher.WindowNeverAppeared('timeout')
                return 'activated', lambda: True
            with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, directory / 'browser')), patch.object(
                launcher, 'browser_pid', side_effect=[1234, None]), patch.object(launcher, 'toggle_window', side_effect=toggle), patch.object(
                launcher, 'stop_browser', return_value=True) as stop:
                launcher.open_dashboard()
            stop.assert_called_once_with(directory / 'browser', 1234)
            self.assertEqual(calls, [(1234, True), (None, False)])

    def test_other_failures_and_unstoppable_browsers_are_not_restarted(self):
        for error, stopped in ((RuntimeError('KWin script failed'), True),
                               (launcher.WindowNeverAppeared('timeout'), False)):
            with tempfile.TemporaryDirectory() as temp, self.subTest(error=error):
                directory = Path(temp)
                with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, directory / 'browser')), patch.object(
                    launcher, 'browser_pid', return_value=1234), patch.object(
                    launcher, 'toggle_window', side_effect=error) as toggle, patch.object(
                    launcher, 'stop_browser', return_value=stopped) as stop, self.assertRaises(RuntimeError):
                    launcher.open_dashboard()
                self.assertEqual(toggle.call_count, 1)
                self.assertEqual(stop.called, isinstance(error, launcher.WindowNeverAppeared))

    def test_stop_browser_signals_only_this_profiles_browser(self):
        with patch.object(launcher, 'browser_pid', return_value=99), patch.object(launcher.os, 'kill') as kill:
            self.assertFalse(launcher.stop_browser(Path('/profile'), 1234) and kill.called)
            kill.assert_not_called()
        states = iter([True, False])
        with patch.object(launcher, 'browser_pid', return_value=1234), patch.object(
                launcher, 'running', side_effect=lambda pid: next(states, False)), patch.object(launcher.os, 'kill') as kill:
            self.assertTrue(launcher.stop_browser(Path('/profile'), 1234))
        kill.assert_called_once_with(1234, launcher.signal.SIGTERM)

    def test_a_zombie_browser_counts_as_stopped(self):
        with patch.object(launcher.Path, 'read_text', return_value='1234 (chrome) Z 1 2'):
            self.assertFalse(launcher.running(1234))
        with patch.object(launcher.Path, 'read_text', return_value='1234 (chro me) S 1 2'):
            self.assertTrue(launcher.running(1234))

    def test_live_browser_failure_is_not_retried_and_never_doubles_windows(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, directory / 'browser')), patch.object(
                launcher, 'browser_pid', return_value=1234), patch.object(
                launcher, 'toggle_window', return_value=('failed', lambda: True)) as toggle:
                with self.assertRaises(RuntimeError):
                    launcher.open_dashboard()
            self.assertEqual(toggle.call_count, 1)

    def test_retry_activates_a_replacement_window_instead_of_closing_it(self):
        with patch.object(launcher, 'control_window', return_value='activated') as control:
            launcher.toggle_window('/chrome', Path('/profile'), 'http://127.0.0.1:8320', 5678, False)
        self.assertFalse(control.call_args.args[5])

    def test_warm_browser_that_exits_during_activation_reports_a_retryable_failure(self):
        with patch.object(launcher, 'control_window', side_effect=RuntimeError('timeout')), patch.object(
                launcher.Path, 'exists', return_value=False):
            result, alive = launcher.toggle_window('/chrome', Path('/profile'), 'http://127.0.0.1:8320', 1234)
            self.assertFalse(alive())  # Inside the patch: PID 1234 can be a real process on this host.
        self.assertIsNone(result)
        with patch.object(launcher, 'control_window', side_effect=RuntimeError('timeout')), patch.object(
                launcher.Path, 'exists', return_value=True):
            with self.assertRaises(RuntimeError):
                launcher.toggle_window('/chrome', Path('/profile'), 'http://127.0.0.1:8320', 1234)

    def test_browser_exit_ends_the_kwin_wait_promptly_and_cleans_up(self):
        try:
            from PyQt6.QtCore import QTimer
            from PyQt6.QtDBus import QDBusConnection, QDBusMessage
        except ImportError:
            self.skipTest('QtDBus is an optional desktop runtime dependency')
        # Run the real Qt event loop/timers against a fake bus, without loading a
        # script into the desktop or opening a browser. The browser dies at 100ms.
        bus = MagicMock()
        browser_running = [True]
        def call(message, *args):
            if message.member() == 'run':
                receiver = bus.registerObject.call_args.args[1]
                QTimer.singleShot(0, lambda: receiver.finished('ready', ''))
                QTimer.singleShot(100, lambda: browser_running.__setitem__(0, False))
            reply = MagicMock()
            reply.type.return_value = QDBusMessage.MessageType.ReplyMessage
            reply.arguments.return_value = [1] if message.member() == 'loadScript' else []
            return reply
        bus.call.side_effect = call
        started = time.monotonic()
        with patch.object(QDBusConnection, 'sessionBus', return_value=bus):
            with self.assertRaisesRegex(RuntimeError, 'se cerró durante la activación'):
                launcher.control_window(1234, Path('/profile'), True, launcher.DEFAULT_URL,
                                        launch=lambda: None, alive=lambda: browser_running[0])
        self.assertLess(time.monotonic() - started, 1, 'must not wait the eight-second KWin deadline')
        self.assertEqual([c.args[0].member() for c in bus.call.call_args_list],
                         ['unloadScript', 'loadScript', 'run', 'unloadScript'])
        bus.unregisterObject.assert_called_once_with('/Activation')
        bus.unregisterService.assert_called_once()

    def test_only_a_launched_window_that_never_appears_is_a_wedged_browser(self):
        try:
            from PyQt6.QtCore import QTimer
            from PyQt6.QtDBus import QDBusConnection, QDBusMessage
        except ImportError:
            self.skipTest('QtDBus is an optional desktop runtime dependency')
        for ready in (True, False):
            bus = MagicMock()
            def call(message, *args):
                if message.member() == 'run' and ready:
                    receiver = bus.registerObject.call_args.args[1]
                    QTimer.singleShot(0, lambda: receiver.finished('ready', ''))
                reply = MagicMock()
                reply.type.return_value = QDBusMessage.MessageType.ReplyMessage
                reply.arguments.return_value = [1] if message.member() == 'loadScript' else []
                return reply
            bus.call.side_effect = call
            with self.subTest(ready=ready), patch.object(QDBusConnection, 'sessionBus', return_value=bus):
                with self.assertRaisesRegex(RuntimeError, 'a tiempo') as caught:
                    # wait=False keeps KWin's deadline at two seconds.
                    launcher.control_window(1234, Path('/profile'), False, launcher.DEFAULT_URL,
                                            launch=lambda: None, alive=lambda: True)
                self.assertEqual(isinstance(caught.exception, launcher.WindowNeverAppeared), ready)

    def test_browser_exit_while_closing_keeps_the_close(self):
        try:
            from PyQt6.QtCore import QTimer
            from PyQt6.QtDBus import QDBusConnection, QDBusMessage
        except ImportError:
            self.skipTest('QtDBus is an optional desktop runtime dependency')
        # A cold browser exits when its last window closes, before KWin's 'closed'
        # reply arrives. That must stay a close, never an error that reopens it.
        bus = MagicMock()
        browser_running = [True]
        def call(message, *args):
            if message.member() == 'run':
                receiver = bus.registerObject.call_args.args[1]
                QTimer.singleShot(50, lambda: browser_running.__setitem__(0, False))
                QTimer.singleShot(200, lambda: receiver.finished('closed', '7'))
            reply = MagicMock()
            reply.type.return_value = QDBusMessage.MessageType.ReplyMessage
            reply.arguments.return_value = [1] if message.member() == 'loadScript' else []
            return reply
        bus.call.side_effect = call
        with patch.object(QDBusConnection, 'sessionBus', return_value=bus):
            result = launcher.control_window(1234, Path('/profile'), True, launcher.DEFAULT_URL,
                                             launch=lambda: None, alive=lambda: browser_running[0])
        self.assertEqual(result, 'closed')

    def test_cold_browser_exit_is_observed_and_reported_as_retryable(self):
        child = MagicMock(pid=1234)
        child.poll.return_value = 1
        def control(*args, alive, **kwargs):
            self.assertFalse(alive(), 'poll must reap even a zombie child')
            raise RuntimeError('browser exited')
        with patch.object(launcher.subprocess, 'Popen', return_value=child), patch.object(
                launcher, 'control_window', side_effect=control):
            result, alive = launcher.toggle_window('/chrome', Path('/profile'), launcher.DEFAULT_URL, None)
        self.assertIsNone(result)
        self.assertFalse(alive())

    def test_applet_request_number_is_accepted_without_changing_the_address(self):
        script = ROOT / 'desktop/plasma-tray/package/contents/code/open_dashboard.py'
        # An empty PATH means no browser can launch even if parsing fell through.
        with tempfile.TemporaryDirectory() as temp:
            done = subprocess.run(['/usr/bin/python3', str(script), '--url', 'http://evil.test', '--request', '7'],
                                  env={'PATH': '', 'XDG_DATA_HOME': temp}, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn('no es local', done.stderr, 'the --url value must be the one validated')

    def test_warm_launch_disables_translation_in_its_dedicated_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            def activate(pid, profile, wait, url, launch, toggle, alive=None):
                self.assertEqual(url, 'http://localhost:9000')
                launch()
                return 'activated'
            with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, directory / 'browser')), patch.object(
                launcher, 'browser_pid', return_value=1234), patch.object(
                launcher, 'control_window', side_effect=activate), patch.object(
                launcher.subprocess, 'Popen') as launch:
                launcher.open_dashboard('http://LOCALHOST:9000/')
                args = launch.call_args.args[0]
                self.assertEqual(args[-1], '--app=http://localhost:9000')
                self.assertIn('--disable-features=Translate', args)
                self.assertIn('--user-data-dir=' + str(directory / 'browser'), args)
                self.assertNotIn('--remote-debugging-port=0', args)
                self.assertEqual(launch.call_count, 1)

    def test_warm_preferences_preserve_unrelated_state_and_use_private_pipes(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            profile = directory / 'browser'
            profile.mkdir()
            state = profile / 'Local State'
            state.write_text(json.dumps({'existing': {'value': 42}, 'background_mode': {'other': True}}))
            child = MagicMock(pid=1234)
            child.wait.return_value = 0
            child.stdout.read1.return_value = b''
            with patch.object(launcher, 'browser_context', return_value=('/chrome', directory, profile)), patch.object(
                launcher, 'browser_pid', side_effect=[None, None, 1234]), patch.object(
                launcher.subprocess, 'Popen', return_value=child) as launch:
                launcher.warm_browser()
            self.assertEqual(json.loads(state.read_text()), {'existing': {'value': 42},
                'background_mode': {'other': True, 'enabled': False}})
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)
            self.assertEqual(launch.call_args.kwargs['stdin'], launcher.subprocess.PIPE)
            self.assertEqual(launch.call_args.kwargs['stdout'], launcher.subprocess.PIPE)
            self.assertIn('--pipe-browser', launch.call_args.args[0])
            child.stdin.close.assert_called_once()
            child.stdout.close.assert_called_once()

    def test_missing_browser_requests_fallback_without_launching(self):
        with patch.object(launcher.shutil, 'which', return_value=None), patch.object(launcher.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(RuntimeError, 'Chrome o Chromium'):
                launcher.open_dashboard()
            launch.assert_not_called()

    def test_invalid_address_never_launches(self):
        with patch.object(launcher, 'browser_context') as context, patch.object(launcher.subprocess, 'Popen') as launch:
            for url in ('http://example.com:8320', 'http://127.0.0.1:8320/../x',
                        'http://[::1]:9000', 'http://127.0.0.2:9000', ''):
                with self.assertRaisesRegex(RuntimeError, 'no es local'):
                    launcher.open_dashboard(url)
            context.assert_not_called()
            launch.assert_not_called()

    def test_addresses_and_app_ids_match_the_widget_rule(self):
        for url, normalized, app_id in [
                ('http://127.0.0.1:8320', 'http://127.0.0.1:8320', 'chrome-127.0.0.1__-Default'),
                # Chrome leaves the port out of the app id.
                ('http://127.0.0.1:9000/', 'http://127.0.0.1:9000', 'chrome-127.0.0.1__-Default'),
                ('HTTP://LOCALHOST:8320', 'http://localhost:8320', 'chrome-localhost__-Default'),
                ('https://127.0.0.1:8443', 'https://127.0.0.1:8443', 'chrome-127.0.0.1__-Default'),
                ('http://ROUTER.LOCALHOST:9000/', 'http://router.localhost:9000', 'chrome-router.localhost__-Default')]:
            self.assertEqual(launcher.normalize_url(url), normalized)
            self.assertEqual(launcher.chrome_app_id(url), app_id)
        for url in ('http://example.com', 'http://127.0.0.010', 'http://127.0.0.1:0', 'http://127.0.0.1:65536',
                    'http://127.0.0.1:8320/x', 'http://127.0.0.١', 'http://127.0.0.2:9000',
                    'http://127.1.2.3', 'http://[::1]:8320', 'http://foo.localhost', None, 'http://127.0.0.1:8320\n?'):
            self.assertIsNone(launcher.normalize_url(url), url)

    def test_profile_is_marked_only_when_this_helper_creates_it(self):
        with tempfile.TemporaryDirectory() as temp:
            created = Path(temp) / 'created'
            launcher.ensure_profile(created)
            self.assertTrue((created / launcher.PROFILE_MARKER).is_file())
            self.assertEqual(created.stat().st_mode & 0o777, 0o700)
            existing = Path(temp) / 'existing'
            existing.mkdir()
            launcher.ensure_profile(existing)
            self.assertFalse((existing / launcher.PROFILE_MARKER).exists())

    def test_symlinked_profile_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            target = data / 'elsewhere'
            target.mkdir()
            (data / 'router-personal-tray').mkdir()
            (data / 'router-personal-tray/browser').symlink_to(target)
            with patch.dict(launcher.os.environ, {'XDG_DATA_HOME': str(data)}), patch.object(
                    launcher.shutil, 'which', return_value='/chrome'):
                with self.assertRaisesRegex(RuntimeError, 'enlace'):
                    launcher.browser_context()


class ExternalPageTests(unittest.TestCase):
    def event(self, target, url, method='Target.targetCreated', kind='page'):
        return {'method': method, 'params': {'targetInfo': {
            'targetId': target, 'url': url, 'type': kind}}}

    def test_url_classification_preserves_dashboard_paths_only_on_allowed_origins(self):
        for url in ('http://127.0.0.1:8320/api/health?x=1', 'https://LOCALHOST:9000/x#y',
                    'http://router.localhost/dashboard'):
            self.assertEqual(launcher.page_url_kind(url), 'dashboard', url)
        for url in ('https://claude.ai/settings/billing', 'https://status.openai.com',
                    'http://127.0.0.2:8320/api/health', 'http://localhost.example.org/',
                    'https://example.org/http://localhost:8320'):
            self.assertEqual(launcher.page_url_kind(url), 'external', url)
        for url in ('about:blank', 'chrome://settings', 'devtools://x', 'chrome-extension://id/x',
                    'data:text/html,hi', 'blob:https://example.org/id', 'file:///tmp/test.html',
                    'ftp://example.org', '', None, 'https:///missing', 'https://example.org:99999',
                    'https://example.org:0', 'https://[broken'):
            self.assertEqual(launcher.page_url_kind(url), 'ignored', url)

    def marker(self, profile='a' * 64, url='https://claude.ai/settings/billing'):
        payload = base64.urlsafe_b64encode(json.dumps({'profile': profile, 'url': url}).encode()).decode().rstrip('=')
        return 'http://127.0.0.1:8320/#router-open=' + payload

    def handler(self):
        self.sequence = 0
        def send(method, params):
            self.sequence += 1
            return self.sequence
        self.send = MagicMock(side_effect=send)
        return launcher.ExternalPages(self.send, '/chrome', Path('/panel'))

    def test_marker_validation_and_preservation_of_provider_fragments(self):
        url = 'https://chatgpt.com/#settings/Billing'
        self.assertEqual(launcher.open_page_marker(self.marker(url=url)), {'profile': 'a' * 64, 'url': url})
        self.assertEqual(launcher.open_page_marker(self.marker(profile='new'))['profile'], 'new')
        for url in ('file:///tmp/x', 'javascript:alert(1)', 'about:blank', 'http://localhost:8320/',
                    'http://127.0.0.1:8320/api/x', 'https://user:pass@example.org/',
                    'https://example.org:99999/', 'https://example.org/\nhi', 'https://example.org/\\hi'):
            self.assertIsNone(launcher.open_page_marker(self.marker(url=url)), url)
        for profile in ('../../Default', 'Router-x', 'A' * 64, '', None, 1):
            self.assertIsNone(launcher.open_page_marker(self.marker(profile=profile)))
        valid = self.marker()
        for url in (valid.replace('/#', '/api/#'), valid.replace('/#', '/?x=1#'),
                    valid.replace('127.0.0.1', 'example.org'), valid + '=',
                    'http://localhost:8320/#router-open=bad',
                    'http://localhost:8320/#router-open=' + 'x' * 16385):
            self.assertIsNone(launcher.open_page_marker(url), url[:100])
        for value in ([], {'profile': 'new'}, {'profile': 'new', 'url': 'https://example.org', 'extra': 1}):
            encoded = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
            self.assertIsNone(launcher.open_page_marker('http://localhost/#router-open=' + encoded))

    def test_account_markers_forward_once_to_distinct_persistent_profiles(self):
        handler = self.handler()
        with patch.object(launcher.subprocess, 'Popen') as launch:
            for account in ('a', 'b'):
                marker = self.marker(profile=account * 64)
                handler.handle(self.event(account, 'about:blank'))
                handler.handle(self.event(account, marker, 'Target.targetInfoChanged'))
                handler.handle(self.event(account, marker, 'Target.targetInfoChanged'))
            self.assertEqual(launch.call_count, 2)
            for account, call in zip(('a', 'b'), launch.call_args_list):
                self.assertEqual(call.args[0], ['/chrome'] + launcher.browser_arguments(
                    Path('/panel'), profile_directory='Router-' + account * 64) +
                                 ['--new-window', 'https://claude.ai/settings/billing'])
                self.assertEqual(sum(arg.startswith('--profile-directory=') for arg in call.args[0]), 1)
                self.assertEqual(call.kwargs, dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL, start_new_session=True))
        self.assertEqual([c.args for c in self.send.call_args_list], [
            ('Target.closeTarget', {'targetId': 'a'}), ('Target.closeTarget', {'targetId': 'b'})])

    def test_generic_links_and_dashboard_targets_are_never_closed(self):
        handler = self.handler()
        with patch.object(launcher.subprocess, 'Popen') as launch:
            handler.handle(self.event('generic', 'https://status.openai.com'))
            for target, url in [('dashboard', 'http://127.0.0.1:8320/'),
                                ('api', 'http://127.0.0.1:8320/api/x'),
                                ('bad-marker', 'http://127.0.0.1:8320/#router-open=bad')]:
                handler.handle(self.event(target, url))
                handler.handle(self.event(target, self.marker(), 'Target.targetInfoChanged'))
                handler.handle(self.event(target, 'https://example.org', 'Target.targetInfoChanged'))
            handler.handle(self.event('worker', self.marker(), kind='service_worker'))
        launch.assert_not_called()
        self.send.assert_not_called()

    def test_unspawnable_account_launcher_leaves_marker_for_fallback(self):
        handler = self.handler()
        with patch.object(launcher.subprocess, 'Popen', side_effect=OSError('missing')) as launch, patch('sys.stderr'):
            handler.handle(self.event('popup', self.marker()))
            handler.handle(self.event('popup', self.marker(), 'Target.targetInfoChanged'))
        launch.assert_called_once()
        self.send.assert_not_called()

    def test_new_account_uses_clean_context_and_disposes_after_last_tab(self):
        handler = self.handler()
        handler.handle(self.event('marker', self.marker(profile='new')))
        self.send.assert_called_once_with('Target.createBrowserContext', {'disposeOnDetach': True})
        handler.handle({'id': 1, 'result': {'browserContextId': 'clean'}})
        self.send.assert_called_with('Target.createTarget', {'url': 'https://claude.ai/settings/billing',
                                                          'newWindow': True, 'browserContextId': 'clean'})
        info = self.event('first', 'https://claude.ai/settings/billing')
        info['params']['targetInfo']['browserContextId'] = 'clean'
        handler.handle(info)
        handler.handle({'id': 2, 'result': {'targetId': 'first'}})
        self.send.assert_called_with('Target.closeTarget', {'targetId': 'marker'})
        info['params']['targetInfo']['targetId'] = 'second'
        handler.handle(info)
        handler.handle({'method': 'Target.targetDestroyed', 'params': {'targetId': 'first'}})
        self.assertIn('clean', handler.contexts)
        handler.handle({'method': 'Target.targetDestroyed', 'params': {'targetId': 'second'}})
        self.send.assert_called_with('Target.disposeBrowserContext', {'browserContextId': 'clean'})
        self.assertFalse(handler.contexts)

    def test_failed_clean_context_or_target_leaves_marker_and_cleans_context(self):
        for failure in ('context', 'target'):
            handler = self.handler()
            handler.handle(self.event('marker', self.marker(profile='new')))
            if failure == 'context':
                handler.handle({'id': 1, 'error': {'message': 'failed'}})
                self.assertEqual(self.send.call_count, 1)
            else:
                handler.handle({'id': 1, 'result': {'browserContextId': 'clean'}})
                handler.handle({'id': 2, 'error': {'message': 'failed'}})
                self.send.assert_called_with('Target.disposeBrowserContext', {'browserContextId': 'clean'})
            self.assertFalse(handler.contexts)
            self.assertNotIn('Target.closeTarget', [c.args[0] for c in self.send.call_args_list])

    def test_pipe_handles_partial_reads_multiple_frames_and_eof(self):
        stream = MagicMock()
        first = {'method': 'Target.targetCreated', 'params': {'title': 'á'}}
        second = {'id': 2, 'result': {}}
        encoded = json.dumps(first, ensure_ascii=False).encode()
        split = encoded.index('á'.encode()) + 1
        stream.read1.side_effect = [encoded[:split], encoded[split:] + b'\0' +
                                   json.dumps(second).encode() + b'\0{"incomplete":', b'']
        self.assertEqual(list(launcher.devtools_messages(stream)), [first, second])
        self.assertEqual(stream.read1.call_count, 3)

    def test_bad_frames_do_not_stop_pipe_drain(self):
        stream = MagicMock()
        stream.read1.side_effect = [b'bad\0[]\0\xff\0{"id":1}\0', b'']
        with patch('sys.stderr'):
            self.assertEqual(list(launcher.devtools_messages(stream)), [{'id': 1}])

    def test_supervisor_drains_events_waits_and_closes_pipes_on_both_exit_codes(self):
        for status in (0, 3):
            with self.subTest(status=status):
                child = MagicMock()
                child.stdout.read1.side_effect = [json.dumps(self.event('p', 'https://example.org')).encode() + b'\0', b'']
                child.wait.return_value = status
                with patch.object(launcher.subprocess, 'Popen') as launch:
                    if status:
                        with self.assertRaisesRegex(RuntimeError, 'terminó con un error'):
                            launcher.supervise_browser(child, '/chrome', Path('/panel'))
                    else:
                        launcher.supervise_browser(child, '/chrome', Path('/panel'))
                commands = [json.loads(call.args[0].rstrip(b'\0')) for call in child.stdin.write.call_args_list]
                self.assertEqual(commands, [
                    {'id': 1, 'method': 'Target.setDiscoverTargets', 'params': {'discover': True}}])
                self.assertEqual(launch.call_count, 0)
                self.assertEqual(child.stdout.read1.call_count, 2)
                child.wait.assert_called_once_with()
                child.stdin.close.assert_called_once_with()
                child.stdout.close.assert_called_once_with()

    def test_broken_input_pipe_still_drains_output_and_preserves_exit_code(self):
        child = MagicMock()
        child.stdin.write.side_effect = BrokenPipeError()
        child.stdin.close.side_effect = BrokenPipeError()
        child.stdout.read1.side_effect = [b'{"id":1}\0', b'{"id":2}\0', b'']
        child.wait.return_value = 1
        with self.assertRaisesRegex(RuntimeError, 'terminó con un error'):
            launcher.supervise_browser(child, '/chrome', Path('/panel'))
        self.assertEqual(child.stdout.read1.call_count, 3)
        child.stdout.close.assert_called_once_with()

    def test_automation_controlled_flag_applies_only_to_the_pipe_launch(self):
        profile = Path('/tmp/fake-profile')
        self.assertIn('--disable-blink-features=AutomationControlled', launcher.pipe_browser_arguments(profile))
        self.assertIn('--remote-debugging-pipe', launcher.pipe_browser_arguments(profile))
        self.assertNotIn('--disable-blink-features=AutomationControlled',
                         launcher.browser_arguments(profile, launcher.DEFAULT_URL))

    def test_dashboard_and_warm_launches_pin_the_default_profile(self):
        # Account windows change Chrome's last-used profile; the panel must not follow it.
        profile = Path('/tmp/fake-profile')
        for arguments in (launcher.browser_arguments(profile, launcher.DEFAULT_URL),
                          launcher.pipe_browser_arguments(profile)):
            self.assertEqual([a for a in arguments if a.startswith('--profile-directory=')],
                             ['--profile-directory=Default'])

    def test_marker_rejects_destinations_that_cannot_be_encoded(self):
        self.assertIsNone(launcher.open_page_marker(self.marker(url='https://example.org/\ud800')))


class ProfileRemovalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='router tray ')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.directory = self.home / 'router-personal-tray'
        self.profile = self.directory / 'browser'
        self.unrelated = self.home / 'unrelated'
        self.unrelated.mkdir()
        (self.unrelated / 'keep').write_text('preserve')
        (self.unrelated / launcher.PROFILE_MARKER).write_text('a marker that is not ours to follow')

    def assertUnrelatedKept(self):
        self.assertEqual((self.unrelated / 'keep').read_text(), 'preserve')
        self.assertTrue((self.unrelated / launcher.PROFILE_MARKER).exists())

    def test_marked_profile_and_lock_are_removed(self):
        self.directory.mkdir()
        launcher.ensure_profile(self.profile)
        (self.profile / 'data').write_text('dedicated profile')
        (self.directory / 'open.lock').write_text('')
        self.assertTrue(installer.remove_browser_profile(self.home))
        self.assertFalse(self.directory.exists())
        self.assertUnrelatedKept()

    def test_unmarked_profile_is_kept(self):
        self.profile.mkdir(parents=True)
        (self.profile / 'data').write_text('not proven ours')
        self.assertFalse(installer.remove_browser_profile(self.home))
        self.assertEqual((self.profile / 'data').read_text(), 'not proven ours')

    def test_symlinked_profile_is_not_followed(self):
        self.directory.mkdir()
        self.profile.symlink_to(self.unrelated)
        self.assertFalse(installer.remove_browser_profile(self.home))
        self.assertTrue(self.profile.is_symlink())
        self.assertUnrelatedKept()

    def test_symlinked_parent_is_not_followed(self):
        (self.unrelated / 'browser').mkdir()
        launcher.ensure_profile(self.unrelated / 'browser/inner')
        (self.unrelated / 'browser' / launcher.PROFILE_MARKER).write_text('marker')
        self.directory.symlink_to(self.unrelated)
        self.assertFalse(installer.remove_browser_profile(self.home))
        self.assertTrue((self.unrelated / 'browser' / launcher.PROFILE_MARKER).exists())
        self.assertUnrelatedKept()

    def test_symlinked_marker_does_not_count(self):
        self.profile.mkdir(parents=True)
        (self.profile / launcher.PROFILE_MARKER).symlink_to(self.unrelated / launcher.PROFILE_MARKER)
        self.assertFalse(installer.remove_browser_profile(self.home))
        self.assertTrue(self.profile.exists())
        self.assertUnrelatedKept()

    def test_nothing_installed_is_fine(self):
        self.assertTrue(installer.remove_browser_profile(self.home))
        self.assertUnrelatedKept()


class FakeDesktop:
    """Every KDE and systemd command is faked; nothing reaches Plasma, KWin or systemd."""

    def __init__(self, trays='1', fail=(), tools=('kpackagetool6', 'qdbus6', 'kreadconfig6', 'kwriteconfig6', 'systemctl')):
        self.calls, self.trays, self.fail, self.tools = [], trays, fail, tools

    def run(self, *args):
        self.calls.append(args)
        if args[0] in self.fail:
            raise subprocess.CalledProcessError(1, args[0], stderr=args[0] + ' failed')
        if args[0] == 'qdbus6' and 'evaluateScript' in args[3]:
            return 'TRAYS=' + self.trays
        return ''

    def which(self, tool):
        return '/usr/bin/' + tool if tool in self.tools else None

    def __enter__(self):
        self.patches = [patch.object(installer, 'run', side_effect=self.run),
                        patch.object(installer.time, 'sleep'),
                        patch.object(installer, 'available_size', return_value=(1920, 1156)),
                        patch.object(installer.shutil, 'which', side_effect=self.which)]
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *error):
        for item in self.patches:
            item.stop()

    def ran(self, *prefix):
        return any(args[:len(prefix)] == prefix for args in self.calls)


class InstallerFlowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='router tray ')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config, self.data = root / 'config', root / 'data'
        (self.data / 'plasma/plasmoids' / installer.PLUGIN).mkdir(parents=True)
        self.unit = self.config / 'systemd/user' / installer.WARM_SERVICE
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text('[Service]\n')
        self.profile = self.data / 'router-personal-tray/browser'
        self.profile.parent.mkdir(parents=True)
        launcher.ensure_profile(self.profile)

    def test_uninstall_without_a_tray_cleans_everything_else(self):
        with FakeDesktop(trays='0') as desktop:
            installer.uninstall(self.config, self.data)
        self.assertTrue(desktop.ran('kpackagetool6', '--type', 'Plasma/Applet', '--remove'))
        self.assertTrue(desktop.ran('qdbus6', 'org.kde.KWin', '/KWin', 'org.kde.KWin.reconfigure'))
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.profile.exists())

    def test_uninstall_without_plasma_continues_and_reports(self):
        with FakeDesktop(tools=('kpackagetool6', 'systemctl', 'kreadconfig6', 'kwriteconfig6')) as desktop:
            with self.assertRaisesRegex(RuntimeError, 'qdbus6'):
                installer.uninstall(self.config, self.data)
        self.assertTrue(desktop.ran('kpackagetool6', '--type', 'Plasma/Applet', '--remove'))
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.profile.exists())

    def test_a_failed_backup_is_reported_and_cleanup_continues(self):
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(self.data), 'LC_ALL': 'en_US.UTF-8'}
        with FakeDesktop() as desktop, \
             patch.object(installer.sys, 'argv', ['install.py', '--uninstall']), \
             patch.dict(installer.os.environ, env), \
             patch.object(installer, 'backup_config', side_effect=PermissionError('State directory is read-only')):
            with self.assertRaisesRegex(RuntimeError, 'configuration backup: State directory is read-only'):
                installer.main()
        self.assertTrue(desktop.ran('kpackagetool6', '--type', 'Plasma/Applet', '--remove'))
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.profile.exists())

    def test_a_failing_tray_script_does_not_stop_cleanup(self):
        with FakeDesktop(fail=('qdbus6',)) as desktop:
            with self.assertRaisesRegex(RuntimeError, 'qdbus6 failed'):
                installer.uninstall(self.config, self.data)
        self.assertTrue(desktop.ran('kpackagetool6', '--type', 'Plasma/Applet', '--remove'))
        self.assertFalse(self.profile.exists())

    def test_tray_timeout_bytes_are_decoded_and_do_not_stop_cleanup(self):
        with FakeDesktop() as desktop:
            original_run = desktop.run
            def run(*args):
                if args[0] == 'qdbus6' and 'evaluateScript' in args[3]:
                    raise subprocess.TimeoutExpired('qdbus6', 30, stderr=b' Tray timed out: \xff \n')
                return original_run(*args)
            with patch.object(installer, 'run', side_effect=run), self.assertRaises(RuntimeError) as error:
                installer.uninstall(self.config, self.data)
        self.assertIn('Tray timed out: \ufffd', str(error.exception))
        self.assertNotIn("b'", str(error.exception))
        self.assertTrue(desktop.ran('kpackagetool6', '--type', 'Plasma/Applet', '--remove'))
        self.assertFalse(self.profile.exists())

    def test_installer_url_argument_uses_the_launchers_host_rule(self):
        with patch.object(installer, 'backup_config'), patch.object(installer, 'install') as install:
            for url in ('http://localhost:9000', 'http://router.localhost:9000', 'http://127.0.0.1:9000'):
                with patch('sys.argv', ['install.py', '--url', url]):
                    installer.main()
                self.assertEqual(install.call_args.args[-1], url)
            install.reset_mock()
            for url in ('http://[::1]:9000', 'http://127.0.0.2:9000'):
                with patch('sys.argv', ['install.py', '--url', url]), patch('sys.stderr'):
                    with self.assertRaises(SystemExit) as error:
                        installer.main()
                self.assertEqual(error.exception.code, 2)
            install.assert_not_called()

    def test_a_service_that_does_not_stop_keeps_the_profile(self):
        with FakeDesktop(fail=('systemctl',)) as desktop:
            with self.assertRaisesRegex(RuntimeError, 'servicio|service'):
                installer.uninstall(self.config, self.data)
        self.assertTrue(desktop.ran('kpackagetool6', '--type', 'Plasma/Applet', '--remove'))
        self.assertTrue((self.profile / launcher.PROFILE_MARKER).exists())

    def test_install_writes_the_rule_for_the_configured_host(self):
        with FakeDesktop() as desktop:
            installer.install(self.config, self.data, 'http://localhost:9000')
        self.assertTrue(desktop.ran('kwriteconfig6', '--file', 'kwinrulesrc', '--group', installer.RULE,
                                    '--key', 'wmclass', 'chrome-localhost__-Default'))

    def test_upgrade_restarts_plasma_so_the_new_applet_runs(self):
        with FakeDesktop() as desktop:
            installer.install(self.config, self.data, installer.launcher.DEFAULT_URL)
        restart = ('systemctl', '--user', 'restart', installer.PLASMA_SERVICE)
        self.assertIn(restart, desktop.calls)
        scripts = [i for i, args in enumerate(desktop.calls) if args[0] == 'qdbus6' and 'evaluateScript' in args[3]]
        self.assertGreater(scripts[0], desktop.calls.index(restart), 'trays are updated in the restarted shell')

    def test_upgrade_waits_for_the_restarted_shell(self):
        answers = iter([subprocess.CalledProcessError(1, 'qdbus6', stderr='no shell'), 'TRAYS=0', 'TRAYS=1'])

        def evaluate(*args):
            if args[0] == 'qdbus6' and 'evaluateScript' in args[3]:
                answer = next(answers)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return ''
        with FakeDesktop() as desktop, patch.object(installer, 'run', side_effect=evaluate):
            installer.install(self.config, self.data, installer.launcher.DEFAULT_URL)
        self.assertIsNone(next(answers, None))

    def test_upgrade_without_systemd_plasma_does_not_restart(self):
        with FakeDesktop() as desktop:
            def run(*args):
                if args[:4] == ('systemctl', '--user', '--quiet', 'is-active'):
                    raise subprocess.CalledProcessError(3, 'systemctl')
                return desktop.run(*args)
            with patch.object(installer, 'run', side_effect=run):
                installer.install(self.config, self.data, installer.launcher.DEFAULT_URL)
        self.assertFalse(desktop.ran('systemctl', '--user', 'restart', installer.PLASMA_SERVICE))

    def test_first_install_does_not_restart_plasma(self):
        installer.shutil.rmtree(self.data / 'plasma/plasmoids' / installer.PLUGIN)
        with FakeDesktop() as desktop:
            installer.install(self.config, self.data, installer.launcher.DEFAULT_URL)
        self.assertFalse(desktop.ran('systemctl', '--user', 'restart', installer.PLASMA_SERVICE))

    def test_install_without_a_tray_fails_before_window_changes(self):
        with FakeDesktop(trays='0') as desktop, self.assertRaises(RuntimeError):
            installer.install(self.config, self.data, installer.launcher.DEFAULT_URL)
        self.assertFalse(desktop.ran('kwriteconfig6'))

    def test_messages_follow_the_system_language(self):
        self.assertTrue(installer.spanish({'LANG': 'es_CL.UTF-8'}))
        self.assertTrue(installer.spanish({'LC_ALL': 'es_ES.UTF-8', 'LANG': 'en_US.UTF-8'}))
        self.assertFalse(installer.spanish({'LC_MESSAGES': 'en_US.UTF-8', 'LANG': 'es_CL.UTF-8'}))
        self.assertFalse(installer.spanish({'LANG': 'de_DE.UTF-8'}))
        self.assertFalse(installer.spanish({}))


class WarmServiceTests(unittest.TestCase):
    def test_install_and_remove_only_the_owned_service(self):
        with tempfile.TemporaryDirectory(prefix='router tray % $ ') as temp:
            config = Path(temp) / 'config'
            package = Path(temp) / 'package'
            unrelated = config / 'systemd/user/unrelated.service'
            unrelated.parent.mkdir(parents=True)
            unrelated.write_text('preserve')
            unit = config / 'systemd/user' / installer.WARM_SERVICE
            with patch.object(installer, 'run') as run:
                installer.set_warm_service(config, Path(temp), package, False)
                text = unit.read_text()
                self.assertIn(' --warm-browser\n', text)
                self.assertIn(str(package).replace('%', '%%').replace('$', '$$'), text)
                self.assertIn('Environment="XDG_DATA_HOME=' + str(Path(temp)).replace('%', '%%') + '"', text)
                self.assertIn('PartOf=graphical-session.target', text)
                self.assertIn('KillMode=control-group', text)
                self.assertIn('Restart=always\n', text, 'a clean Chrome exit must not leave the tray cold')
                run.assert_called_with('systemctl', '--user', 'enable', '--now', installer.WARM_SERVICE)
                installer.set_warm_service(config, Path(temp), package, True)
                self.assertFalse(unit.exists())
                self.assertEqual(unrelated.read_text(), 'preserve')
                self.assertIn(('systemctl', '--user', 'disable', '--now', installer.WARM_SERVICE),
                              [c.args for c in run.call_args_list])



class WindowRuleTests(unittest.TestCase):
    """KWin rule install/remove with every KDE command faked; never runs kreadconfig6 or kwriteconfig6."""

    def apply(self, existing, remove, url='http://127.0.0.1:8320', remembered=None, workarea=(1920, 1156)):
        calls = []

        def fake_run(*args):
            calls.append(args)
            if args[0] == 'kreadconfig6':
                return existing if args[args.index('--group') + 1] == 'General' else (remembered or {}).get(args[-1], '')
            return ''

        with patch.object(installer, 'run', side_effect=fake_run), patch.object(
                installer, 'available_size', return_value=workarea) as area:
            installer.set_window_rule(remove, url)
            if remove:
                area.assert_not_called()
        general = {args[args.index('--key') + 1]: args[-1] for args in calls
                   if args[0] == 'kwriteconfig6' and args[args.index('--group') + 1] == 'General'}
        rule = [args for args in calls if args[0] == 'kwriteconfig6' and args[args.index('--group') + 1] == installer.RULE]
        self.assertEqual(calls[-1], ('qdbus6', 'org.kde.KWin', '/KWin', 'org.kde.KWin.reconfigure'))
        return general, rule

    def test_install_appends_rule_and_keeps_unrelated_rules(self):
        general, rule = self.apply('whatsapp-companion-tray-only', remove=False)
        self.assertEqual(general, {'rules': 'whatsapp-companion-tray-only,' + installer.RULE, 'count': '2'})
        self.assertEqual({args[-2]: args[-1] for args in rule if args[-1] != '--delete'},
                         {**installer.rule_keys('http://127.0.0.1:8320'), 'size': '1728,1040'})
        self.assertEqual(installer.rule_keys('http://127.0.0.1:8320')['wmclass'], 'chrome-127.0.0.1__-Default')

    def test_reinstall_does_not_duplicate_the_rule(self):
        general, _ = self.apply('whatsapp-companion-tray-only,' + installer.RULE, remove=False)
        self.assertEqual(general, {'rules': 'whatsapp-companion-tray-only,' + installer.RULE, 'count': '2'})

    def test_remember_rules_start_normal_and_preserve_a_manual_resize_on_upgrade(self):
        defaults = installer.rule_keys(installer.launcher.DEFAULT_URL)
        self.assertEqual([defaults[k] for k in ('sizerule', 'maximizehorizrule', 'maximizevertrule')], ['4'] * 3)
        self.assertEqual([defaults[k] for k in ('maximizehoriz', 'maximizevert')], ['false'] * 2)
        remembered = dict(size='1180,760', maximizehoriz='false', maximizevert='false')
        _, rule = self.apply(installer.RULE, remove=False, remembered=remembered)
        written = {args[-2]: args[-1] for args in rule if args[-1] != '--delete'}
        self.assertEqual({key: written[key] for key in remembered}, remembered)

    def test_upgrade_clears_old_maximized_default_and_replaces_invalid_sizes(self):
        for size in ('', 'garbage', '-1,760', '0,760', '1,1', '1920,1156', '9999,9999'):
            _, rule = self.apply(installer.RULE, remove=False,
                                 remembered=dict(size=size, maximizehoriz='true', maximizevert='true'))
            written = {args[-2]: args[-1] for args in rule if args[-1] != '--delete'}
            self.assertEqual(written['size'], '1728,1040', size)
            self.assertEqual(written['maximizehoriz'], 'false')
            self.assertEqual(written['maximizevert'], 'false')

    def test_fractional_scale_workarea_sets_a_proportional_normal_size(self):
        _, rule = self.apply('', remove=False, workarea=(2057, 1204))
        written = {args[-2]: args[-1] for args in rule if args[-1] != '--delete'}
        self.assertEqual(written['size'], '1851,1084')

    def test_workarea_query_uses_logical_dimensions_and_has_a_bounded_fallback(self):
        with patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, '2057,1204\n', '')) as query:
            self.assertEqual(installer.available_size(), (2057, 1204))
            self.assertEqual(query.call_args.kwargs['timeout'], 12)
        for output in ('', '0,1204', '2057,-1', 'not geometry'):
            with patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, output, '')):
                self.assertEqual(installer.available_size(), (1280, 800))
        with patch.object(installer.subprocess, 'run', side_effect=subprocess.TimeoutExpired('query', 12)):
            self.assertEqual(installer.available_size(), (1280, 800))

    def test_uninstall_deletes_only_the_dedicated_rule(self):
        general, rule = self.apply(installer.RULE + ',whatsapp-companion-tray-only', remove=True)
        self.assertEqual(general, {'rules': 'whatsapp-companion-tray-only', 'count': '1'})
        self.assertEqual(sorted(args[-2] for args in rule), sorted([*installer.rule_keys(installer.launcher.DEFAULT_URL), 'size']))
        self.assertTrue(all(args[-1] == '--delete' for args in rule))

    def test_a_changed_host_replaces_the_rule_without_duplicates(self):
        general, rule = self.apply('whatsapp-companion-tray-only,' + installer.RULE, remove=False, url='http://router.localhost:9000')
        self.assertEqual(general, {'rules': 'whatsapp-companion-tray-only,' + installer.RULE, 'count': '2'})
        self.assertIn(('kwriteconfig6', '--file', 'kwinrulesrc', '--group', installer.RULE, '--key', 'wmclass',
                       'chrome-router.localhost__-Default'), rule)

    def test_first_install_without_existing_rules(self):
        general, _ = self.apply('', remove=False)
        self.assertEqual(general, {'rules': installer.RULE, 'count': '1'})


class PackageTests(unittest.TestCase):
    PACKAGE = ROOT / 'desktop/plasma-tray/package'

    def test_settings_hold_the_address_and_language(self):
        schema = (self.PACKAGE / 'contents/config/main.xml').read_text()
        self.assertIn('<entry name="dashboardUrl" type="String">\n      <default>http://127.0.0.1:8320</default>', schema)
        self.assertIn('<entry name="language" type="String">', schema)
        page = (self.PACKAGE / 'contents/ui/configGeneral.qml').read_text()
        self.assertIn('property alias cfg_dashboardUrl: urlField.text', page)
        qml = (self.PACKAGE / 'contents/ui/main.qml').read_text()
        self.assertIn('RouterStatus.dashboardUrl(Plasmoid.configuration.dashboardUrl)', qml)
        self.assertIn('" --url " + quote(dashboardUrl)', qml)
        self.assertIn('RouterStatus.language(Plasmoid.configuration.language, Qt.locale().uiLanguages)', qml)
        self.assertNotIn('switchLanguage', qml)
        self.assertIn('String(window.resourceClass) === expectedClass',
                      (self.PACKAGE / 'contents/code/activate.js').read_text())


if __name__ == '__main__':
    unittest.main()
