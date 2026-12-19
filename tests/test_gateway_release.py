import contextlib
import datetime as dt
from http.client import IncompleteRead
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from test_operations import ops, probe

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_check', ROOT / 'scripts/check-gateway-release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'gateway-release.json'
        self.now = 1800000000
        self.gateway = dict(online=True, checked_at=dt.datetime.fromtimestamp(self.now, dt.timezone.utc).isoformat(),
                            gateway_version='8.0.47', accounts=[])

    def response(self, payload, etag='"release-1"'):
        response = io.BytesIO(json.dumps(payload).encode())
        response.headers = {'ETag': etag}
        return response

    def test_anonymous_bounded_request_ignores_drafts_prereleases_and_sorts_versions(self):
        payload = [dict(tag_name=tag, draft=draft, prerelease=pre) for tag, draft, pre in (
            ('v9.0.0', True, False), ('v8.1.0', False, True), ('v8.0.99-rc1', False, False),
            ('v8.0.9', False, False), ('v8.0.48', False, False), ('v8.0.47', False, False))]
        with patch.object(release, 'urlopen', return_value=self.response(payload)) as fetch:
            self.assertTrue(release.check(self.path, now=self.now))
        request = fetch.call_args.args[0]
        self.assertEqual(request.full_url, release.API)
        self.assertEqual(fetch.call_args.kwargs, {'timeout': 10})
        self.assertNotIn('Authorization', request.headers)
        state = json.loads(self.path.read_text())
        self.assertEqual(state['latest_version'], '8.0.48')
        self.assertEqual(state['status'], 'ok')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def seed(self):
        release.save(self.path, dict(version=1, latest_version='8.0.48', etag='"cached"', checked_at='previous'))

    def test_rate_limits_retain_success_and_honor_backoff_without_retrying(self):
        for code in (403, 429):
            self.seed()
            error = HTTPError(release.API, code, 'PRIVATE RESPONSE',
                              {'Retry-After': '7200', 'X-RateLimit-Reset': str(self.now + 5400)}, None)
            with patch.object(release, 'urlopen', side_effect=error) as fetch:
                self.assertFalse(release.check(self.path, now=self.now))
                self.assertFalse(release.check(self.path, now=self.now + 100))
                self.assertEqual(fetch.call_count, 1)
            state = json.loads(self.path.read_text())
            self.assertEqual(state['retry_after'], self.now + 7200)
            self.assertEqual(state['latest_version'], '8.0.48')
            self.assertEqual(state['checked_at'], 'previous')
            self.assertEqual(state['error'], 'rate_limited')
            self.assertNotIn('PRIVATE', self.path.read_text())

    def test_etag_not_modified_refreshes_observation(self):
        self.seed()
        with patch.object(release, 'urlopen', side_effect=HTTPError(release.API, 304, '', {}, None)) as fetch:
            self.assertTrue(release.check(self.path, now=self.now))
        self.assertEqual(fetch.call_args.args[0].get_header('If-none-match'), '"cached"')
        self.assertEqual(json.loads(self.path.read_text())['latest_version'], '8.0.48')

    def test_timeout_invalid_payload_and_http_errors_preserve_previous_observation(self):
        for error, calls, reason in (
                (TimeoutError('PRIVATE'), 3, 'TimeoutError'), (URLError('PRIVATE'), 3, 'URLError'),
                (URLError(ConnectionResetError('PRIVATE')), 3, 'ConnectionResetError'),
                (IncompleteRead(b'PRIVATE'), 3, 'IncompleteRead'),
                (HTTPError(release.API, 500, 'PRIVATE', {}, None), 1, None)):
            self.seed()
            with patch.object(release, 'urlopen', side_effect=error) as fetch, \
                    patch.object(release.time, 'sleep') as sleep:
                self.assertFalse(release.check(self.path, now=self.now))
            self.assertEqual(fetch.call_count, calls)
            self.assertEqual(sleep.call_args_list, [unittest.mock.call(10)] * (calls - 1))
            state = json.loads(self.path.read_text())
            self.assertEqual((state['latest_version'], state['checked_at']), ('8.0.48', 'previous'))
            self.assertEqual(state.get('reason'), reason)
            self.assertNotIn('PRIVATE', self.path.read_text())
        for payload in ({}, [], [dict(tag_name='v9.0.0', draft=False, prerelease=True)]):
            self.seed()
            with patch.object(release, 'urlopen', return_value=self.response(payload)) as fetch:
                self.assertFalse(release.check(self.path, now=self.now))
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(json.loads(self.path.read_text())['latest_version'], '8.0.48')

    def test_a_connection_dropped_after_resume_is_retried_and_its_class_logged(self):
        self.seed()
        payload = [dict(tag_name='v8.0.49', draft=False, prerelease=False)]
        with patch.object(release, 'urlopen', side_effect=[ConnectionResetError('PRIVATE'), self.response(payload)]) \
                as fetch, patch.object(release.time, 'sleep') as sleep:
            self.assertTrue(release.check(self.path, now=self.now))
        self.assertEqual((fetch.call_count, sleep.call_count), (2, 1))
        state = json.loads(self.path.read_text())
        self.assertEqual((state['status'], state['latest_version']), ('ok', '8.0.49'))
        self.assertNotIn('reason', state)
        self.seed()
        output = io.StringIO()
        with patch.object(release, 'wait_for_network'), \
                patch.object(release, 'urlopen', side_effect=URLError(ConnectionResetError('PRIVATE'))), \
                patch.object(release.time, 'sleep'), \
                patch('sys.argv', ['check-gateway-release.py', '--state', str(self.path)]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(release.main(), 1)
        self.assertEqual(output.getvalue(), 'Gateway release check unavailable (ConnectionResetError); '
                                            'previous observation retained.\n')

    def test_waits_for_a_real_connection_within_one_deadline_after_resume(self):
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds
        def offline(*args, **kwargs):
            clock[0] += 5  # Each failed probe spends its whole timeout.
            raise OSError('offline')
        connection = Mock()
        probes = Mock(side_effect=[OSError('offline'), OSError('offline'), connection])
        with patch.object(release.socket, 'create_connection', probes), \
                patch.object(release.time, 'sleep', side_effect=sleep), \
                patch.object(release.time, 'monotonic', side_effect=lambda: clock[0]):
            release.wait_for_network()
        self.assertEqual(probes.call_args, unittest.mock.call(('api.github.com', 443), timeout=5))
        connection.close.assert_called_once()
        self.assertEqual(clock[0], 30)
        clock[0] = 0.0
        with patch.object(release.socket, 'create_connection', side_effect=offline), \
                patch.object(release.time, 'sleep', side_effect=sleep), \
                patch.object(release.time, 'monotonic', side_effect=lambda: clock[0]):
            release.wait_for_network()
        # Gives up at the deadline plus at most one probe timeout, well inside TimeoutStartSec=300.
        self.assertLessEqual(clock[0], 185)
        self.assertGreaterEqual(clock[0], 180)

    def test_one_normal_notice_per_version_survives_failure_outage_restart_and_upgrade(self):
        self.seed()
        store = ops.NoticeStore(self.root / 'notices.json', self.root)
        store.update(self.gateway, self.now)
        notice, = store.view()['items']
        self.assertEqual(notice['message'], 'Gateway 8.0.48 is available (running 8.0.47)')
        self.assertEqual(notice['urgency'], 'normal')
        self.assertEqual(notice['kind'], 'gateway_release')
        identity = notice['id']
        self.path.write_text('{broken')
        store.update(dict(self.gateway, online=False, gateway_version=None), self.now + 5)
        self.assertEqual(store.view()['items'][0]['id'], identity)
        self.seed()
        store = ops.NoticeStore(self.root / 'notices.json', self.root)
        store.update(self.gateway, self.now + 10)
        self.assertEqual(store.view()['items'][0]['id'], identity)
        upgraded = dict(self.gateway, gateway_version='v8.0.48')
        store.update(upgraded, self.now + 15)
        self.assertFalse(store.view()['items'])
        # Keep version identities beyond the ordinary 90-day notice expiry.
        later = self.now + 100 * 86400
        upgraded['checked_at'] = dt.datetime.fromtimestamp(later, dt.timezone.utc).isoformat()
        store.update(upgraded, later)
        self.assertIn('gateway:release:8.0.48', store.rows)
        release.save(self.path, dict(latest_version='8.0.49'))
        store.update(upgraded, later)
        notice, = store.view()['items']
        self.assertIn('8.0.49', notice['message'])
        self.assertNotEqual(notice['id'], identity)

    def test_upgrade_outcomes_become_notices_for_a_week(self):
        event = dict(id='a' * 24, at=self.now, message='Gateway upgraded to 8.0.48 (from 8.0.47); smoke test passed')
        for case, upgrade, now, expected in (
                ('success', dict(events=[event]), self.now + 60, 'normal'),
                ('rollback', dict(events=[dict(event, urgency='critical')]), self.now, 'critical'),
                ('expired', dict(events=[event]), self.now + 8 * 86400, None),
                ('malformed', dict(events=[dict(event, at='soon'), 'junk']), self.now, None),
                ('missing', {}, self.now, None)):
            with self.subTest(case):
                notices = ops.candidates(dict(self.gateway, online=False), now, upgrade=upgrade)
                self.assertEqual([n['urgency'] for n in notices.values() if n['kind'] == 'gateway_upgrade'],
                                 [expected] if expected else [])
        store = ops.NoticeStore(self.root / 'notices.json', self.root)
        (self.root / 'gateway-upgrade.json').write_text(json.dumps(dict(version=1, events=[event])))
        store.update(self.gateway, self.now)
        notice, = store.view()['items']
        self.assertEqual((notice['kind'], notice['message']), ('gateway_upgrade', event['message']))
        store.update(self.gateway, self.now + 8 * 86400)
        self.assertFalse(store.view()['items'])

    def test_unknown_running_versions_do_not_invent_or_clear_release_notices(self):
        self.seed()
        for version in (None, 'dev', '8.0.48-rc1', '9' * 5000 + '.0.1'):
            gateway = dict(self.gateway, gateway_version=version)
            self.assertFalse(ops.candidates(gateway, self.now, release=json.loads(self.path.read_text())))

    def test_desktop_release_delivery_is_deduplicated_after_90_days(self):
        notice = dict(id='version-48', email='Gateway', kind='gateway_release', urgency='normal',
                      message='Gateway 8.0.48 is available (running 8.0.47)')
        response = lambda: io.StringIO(json.dumps(dict(notifications=dict(available=True, items=[notice]))))
        with patch.object(probe, 'STATE', self.root), patch.object(probe, 'urlopen', side_effect=lambda *a, **k: response()), \
                patch.object(probe.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=1000)), \
                patch.object(probe.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as send:
            probe.deliver()
            ledger = json.loads((self.root / 'desktop-delivery.json').read_text())
            self.assertIn('gateway-release:version-48', ledger)
            ledger['gateway-release:version-48'] = '2000-01-01T00:00:00+00:00'
            (self.root / 'desktop-delivery.json').write_text(json.dumps(ledger))
            probe.deliver()
            self.assertEqual(send.call_count, 1)
            self.assertIn('gateway-release:version-48', json.loads((self.root / 'desktop-delivery.json').read_text()))


if __name__ == '__main__':
    unittest.main()
