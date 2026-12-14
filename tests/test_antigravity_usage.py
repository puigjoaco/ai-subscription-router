import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('antigravity_usage', ROOT / 'scripts/collect-antigravity-usage.py')
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
sys.path.insert(0, str(ROOT / 'dashboard'))
spec = importlib.util.spec_from_file_location('dashboard', ROOT / 'dashboard/server.py')
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

NOW = 1796730000
TOKEN = 'private-test-token'


def payload(*groups):
    return {'status': 'SUCCESS', 'conversation_id': 'secret-conversation', 'response': 'secret text',
            'command': {'name': 'usage', 'data': {'groups': list(groups)}}}


def group(name, *buckets):
    return {'name': name, 'description': 'project-123 person@example.com', 'buckets': list(buckets)}


def bucket(window, fraction=None, reset='2026-12-08T14:56:15Z', **extra):
    row = {'id': 'gemini-' + window, 'name': 'Limit', 'window': window, 'reset_time': reset, **extra}
    if fraction is not None:
        row['remaining_fraction'] = fraction
    return row


class AntigravityUsageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.snapshot = self.root / 'watch/antigravity.json'
        self.snapshot.parent.mkdir()
        tools = self.root / 't3/tools'
        self.binary = tools / 'versions' / ('a' * 64) / 'antigravity'
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text('#!/bin/sh\n')
        self.binary.chmod(0o755)
        (tools / 'active.json').write_text(json.dumps({'releaseId': 'a' * 64}))
        self.install(version='1.5.26')
        self.token = self.root / 't3/providers/profile/antigravity-acp/antigravity-oauth-token'
        self.token.parent.mkdir(parents=True)
        self.token.write_text(json.dumps({'access_token': TOKEN}))
        for name, value in (('TOOLS', tools), ('PROFILES', self.root / 't3/providers'),
                            ('USAGE_HOME', self.root / 'state/antigravity-usage-home')):
            patcher = patch.object(collector, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def install(self, version):
        (self.binary.parent / '.install-complete.json').write_text(json.dumps({'version': version}))

    def test_managed_cli_and_profiles_follow_the_same_absolute_t3_home(self):
        for configured, home in (('', self.root / '.t3'), (str(self.root / 'custom'), self.root / 'custom')):
            with patch.dict(os.environ, HOME=str(self.root), T3CODE_HOME=configured):
                module = importlib.util.module_from_spec(collector.__spec__)
                collector.__spec__.loader.exec_module(module)
                self.assertEqual(module.TOOLS, home / 'tools/antigravity-acp/linux-x64')
                self.assertEqual(module.PROFILES, home / 'userdata/providers/antigravity')
        with patch.dict(os.environ, T3CODE_HOME='relative'), self.assertRaisesRegex(ValueError, 'absolute'):
            collector.__spec__.loader.exec_module(importlib.util.module_from_spec(collector.__spec__))

    def test_only_unused_rolling_deadlines_are_hidden(self):
        for name, seconds in [('5h', 18000), ('weekly', 604800)]:
            for fraction, offset, extra, hidden in [(1, 3, {}, True), (1, -400, {}, False),
                                                     (.928, 3, {}, False), (.99999, 3, {}, False),
                                                     (1, 3, {'description': 'Fixed'}, False)]:
                reset = NOW + seconds + offset
                raw = payload(group('Gemini', bucket(name, fraction, reset, **extra)))
                row, = collector.parse_usage(raw, NOW)
                self.assertEqual(row['resets_at'], None if hidden else reset)
                self.assertEqual(row['used'] == 0, fraction == 1)

    def test_parser_allowlists_groups_windows_and_resets(self):
        gemini = group('Gemini Models', bucket('weekly', .799136757850647, '2026-12-14T16:18:44.123456789Z'),
                       bucket('5h', .9856430888175964))
        cases = [
            ('real shape, 5-hour first, 1970 means no reset', payload(gemini, group(
                'Claude and GPT models', bucket('weekly', 1, '1970-01-01T00:00:00Z'), bucket('5h', 1, '1970-01-01T00:00:00Z'))),
             [('Gemini Models', '5h', 1.44, 1796741775.0), ('Gemini Models', 'weekly', 20.09, 1797265124.123456),
              ('Claude and GPT models', '5h', 0, None), ('Claude and GPT models', 'weekly', 0, None)]),
            ('omitted fraction with a reset is exhausted', payload(group('G', bucket('5h'))), [('G', '5h', 100, 1796741775.0)]),
            ('tiny positive fraction is still usable', payload(group('G', bucket('5h', .00001))),
             [('G', '5h', 99.999, 1796741775.0)]),
            ('invalid buckets and names are dropped', payload(
                group('G', bucket('monthly', .5), bucket('5h', 1.5), bucket('5h', True), bucket('5h', '0.5'),
                      bucket('5h', .25), bucket('5h', .75), bucket('weekly', .5, 'soon')),
                group('x' * 80, bucket('5h', .5)), group(TOKEN + '{}', bucket('5h', .5)), group(None, bucket('5h', .5))),
             [('G', '5h', 75, 1796741775.0), ('G', 'weekly', 50, None)]),
        ]
        for name, raw, expected in cases:
            with self.subTest(name):
                rows = collector.parse_usage(raw)
                self.assertEqual([(w['group'], w['window'], w['used'], w['resets_at']) for w in rows], expected)
                self.assertEqual({tuple(w) for w in rows}, {('group', 'window', 'used', 'remaining', 'resets_at')})
        for raw, error in ((None, 'parse'), (dict(payload(gemini), status='ERROR'), 'parse'),
                           (payload(group('G', bucket('day', .5))), 'no_usage_data')):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                collector.parse_usage(raw)

    def test_collect_states_keep_last_good_reading_and_skip_google_without_sign_in(self):
        good = payload(group('Gemini Models', bucket('5h', .9)))
        first = collector.collect(self.snapshot, NOW, run=lambda binary, token: good)
        self.assertEqual(first['status'], 'ok')
        self.assertEqual(oct(self.snapshot.stat().st_mode & 0o777), '0o640')
        text = self.snapshot.read_text()
        for secret in (TOKEN, 'secret', 'project-123', 'example.com', 'Limit'):
            self.assertNotIn(secret, text)

        def fail(code):
            def run(binary, token):
                raise ValueError(code)
            return run

        def unused(binary, token):
            raise AssertionError('no CLI run expected')

        cases = [('timeout', fail('cli_timeout'), None, 'cli_timeout'),
                 ('unknown failure text is not published', fail('token ' + TOKEN), None, 'cli_error'),
                 ('outdated CLI', unused, '1.5.21', 'cli_outdated'),
                 ('missing CLI', unused, 'broken', 'cli_missing')]
        for index, (name, run, version, error) in enumerate(cases, 1):
            with self.subTest(name):
                self.install(version or '1.5.26')
                data = collector.collect(self.snapshot, NOW + index * 600, run=run)
                self.assertEqual((data['status'], data['error']), ('error', error))
                self.assertEqual((data['windows'], data['measured_at']), (first['windows'], first['measured_at']))
                self.assertNotIn(TOKEN, self.snapshot.read_text())
        self.install('1.5.26')
        self.token.unlink()
        data = collector.collect(self.snapshot, NOW + 3000, run=unused)
        self.assertEqual((data['error'], data['windows'], data['measured_at']), ('not_signed_in', [], None))
        with patch.object(collector, 'PROFILES', self.root / 'missing'):
            self.assertIsNone(collector.collect(self.root / 'none.json', NOW, run=unused))
        self.assertFalse((self.root / 'none.json').exists())

    def test_reset_triggers_one_read_even_if_still_expired_and_shares_budget_with_manual(self):
        run = Mock(return_value=payload(group('Gemini Models', bucket('weekly', .8, NOW + 150),
                                              bucket('5h', 0, NOW + 90))))
        first = collector.collect(self.snapshot, NOW, run)
        with patch.object(app, 'CLAUDE_USAGE', self.snapshot), patch.object(app.time, 'time', return_value=NOW + 5):
            account = app.antigravity_group()['accounts'][0]
            self.assertEqual(account['usage_refresh']['available_at'], collector.stamp(NOW + 60))
            self.assertEqual(account['quota_profile'], first['profile_id'])
            self.assertNotIn(first['profile_tag'], json.dumps(account))
        for elapsed, manual, calls in ((59, True, 1), (60, False, 1), (90, False, 2), (149, True, 2),
                                       (150, False, 3), (210, False, 3), (211, True, 4), (810, False, 4),
                                       (811, False, 5)):
            collector.collect(self.snapshot, NOW + elapsed, run, manual=manual)
            self.assertEqual(run.call_count, calls)

    def test_error_stale_or_changed_profile_cannot_drive_reset_read_or_leak_old_quota(self):
        run = Mock(return_value=payload(group('G', bucket('weekly', 0, NOW + 90))))
        first = collector.collect(self.snapshot, NOW, run)
        for changes in (dict(measured_at=collector.stamp(NOW - 1800)), dict(status='error', error='cli_timeout')):
            collector.publish(self.snapshot, dict(first, **changes))
            self.assertIsNone(collector.collect(self.snapshot, NOW + 100, run))
        collector.publish(self.snapshot, first)
        folder = self.token.parent.parent
        folder.rename(folder.with_name('another'))
        changed = collector.collect(self.snapshot, NOW + 50, run)
        self.assertEqual((changed['windows'], changed['measured_at'], run.call_count), ([], None, 1))
        run.side_effect = ValueError('cli_timeout')
        failed = collector.collect(self.snapshot, NOW + 60, run)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(failed['windows'], [])
        self.assertNotEqual(first['profile_id'], failed['profile_id'])
        self.assertNotIn('another', self.snapshot.read_text())

    def test_observed_signout_rotates_chart_and_profile_removal_clears_only_own_snapshot(self):
        run = Mock(return_value=payload(group('G', bucket('5h', .8))))
        first = collector.collect(self.snapshot, NOW, run)
        self.token.unlink()
        self.assertEqual(collector.collect(self.snapshot, NOW + 60, run)['windows'], [])
        self.token.touch()
        second = collector.collect(self.snapshot, NOW + 120, run, manual=True)
        self.assertNotEqual(first['profile_id'], second['profile_id'])
        handoff = self.snapshot.with_name('antigravity-requests.json')
        handoff.write_text('[]')
        with patch.object(collector, 'PROFILES', self.root / 'missing'):
            collector.collect(self.snapshot, NOW + 121, run)
            collector.collect(handoff, NOW + 121, run)
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(handoff.read_text(), '[]')
        self.assertEqual(run.call_count, 2)

    def test_only_queued_socket_requests_bypass_ten_minute_interval(self):
        with patch.dict(os.environ, LISTEN_PID=str(os.getpid()), LISTEN_FDS='1'), \
                patch.object(collector.select, 'select', side_effect=[([], [], []), ([3], [], [])]):
            self.assertFalse(collector.manual_request())
            self.assertTrue(collector.manual_request())

    def test_profile_replaced_during_read_discards_result(self):
        def replace(binary, token):
            token.rename(token.with_name('previous'))
            token.touch()
            return payload(group('G', bucket('5h', .8)))
        data = collector.collect(self.snapshot, NOW, replace)
        self.assertEqual((data['error'], data['profile_id'], data['windows']), ('no_usage_data', None, []))

    def test_same_profile_replacement_cannot_inherit_alert_or_history(self):
        run = Mock(return_value=payload(group('Gemini', bucket('5h', .9))))
        first = collector.collect(self.snapshot, NOW, run)
        self.token.rename(self.token.with_name('previous'))
        self.token.touch()
        second = collector.collect(self.snapshot, NOW + 600, run)
        self.assertNotEqual(first['profile_id'], second['profile_id'])

    def test_renewal_keeps_low_notice_and_refill_alert_but_switching_owner_does_not(self):
        run = Mock(return_value=payload(group('Gemini', bucket('5h', 0), bucket('weekly', .9))))
        notices = app.NoticeStore(self.root / 'notices.json', self.root)
        with patch.object(app, 'CLAUDE_USAGE', self.snapshot):
            self.token.write_text(json.dumps(dict(id_token_email='one@example.test')))
            first = collector.collect(self.snapshot, NOW, run)
            arm = dict(profile=first['profile_id'], enabled=True, measured=first['measured_at'])
            notices.gemini(app.antigravity_group, now=NOW, change=arm)
            initial = notices.view()
            self.assertEqual(initial['items'][0]['kind'], 'gemini_low')
            for offset, owner in [(600, 'ONE@example.test'), (1200, 'one@example.test')]:
                if offset == 1200:
                    self.token.rename(self.token.with_name('previous'))
                self.token.write_text(json.dumps(dict(id_token_email=owner, access_token=TOKEN)))
                renewed = collector.collect(self.snapshot, NOW + offset, run)
                self.assertEqual(first['profile_id'], renewed['profile_id'])
                self.assertNotIn('example.test', self.snapshot.read_text())
                notices.gemini(app.antigravity_group, now=NOW + offset)
                self.assertEqual(notices.view(), initial)
            self.token.write_text(json.dumps(dict(id_token_email='two@example.test')))
            switched = collector.collect(self.snapshot, NOW + 1260, run)
            self.assertNotEqual(first['profile_id'], switched['profile_id'])
            notices.gemini(app.antigravity_group, now=NOW + 1260)
            self.assertIsNone(notices.view()['gemini_waiting'])

    def test_cli_runs_like_t3_with_a_private_token_copy(self):
        probe = self.root / 'probe.json'
        self.binary.write_text(f'''#!{sys.executable}
import json, os, sys
home = os.environ['HOME']
token = os.path.join(home, '.gemini/antigravity-cli/antigravity-oauth-token')
json.dump({{'args': sys.argv[1:], 'cwd': os.getcwd(), 'env': dict(os.environ), 'stdin': sys.stdin.read(),
           'token': open(token).read(), 'modes': [oct(os.stat(p).st_mode & 0o777) for p in (home, os.path.dirname(token), token)]}},
          open({str(probe)!r}, 'w'))
print(json.dumps({{'command': {{'data': {{'groups': [{{'name': 'G', 'buckets': [{{'window': 'weekly', 'remaining_fraction': 0.5}}]}}]}}}}}}))
''')
        with patch.dict(os.environ, {'SECRET_ENV': 'x'}, clear=False):
            os.environ.pop('SSH_CONNECTION', None)
            data = collector.collect(self.snapshot, NOW)
        seen = json.loads(probe.read_text())
        self.assertEqual(data['windows'], [{'group': 'G', 'window': 'weekly', 'used': 50.0, 'remaining': 50.0, 'resets_at': None}])
        self.assertEqual(seen['args'], ['usage', '--json'])
        self.assertEqual((seen['cwd'], seen['env']['HOME']), (str(collector.USAGE_HOME), str(collector.USAGE_HOME)))
        self.assertEqual(set(seen['env']) - {'LC_CTYPE'}, {'PATH', 'HOME', 'AGY_ACP_FORCE_FILE_STORAGE',
                                                         'AGY_CLI_DISABLE_AUTO_UPDATE', 'SSH_CONNECTION'})
        self.assertEqual((seen['stdin'], seen['token'], seen['modes']), ('', self.token.read_text(), ['0o700'] * 2 + ['0o600']))
        self.assertEqual(self.token.read_text(), json.dumps({'access_token': TOKEN}))

    def test_requests_read_model_calls_after_the_cutover_without_text(self):
        def pb(*pairs):
            def varint(n):
                return bytes([n & 0x7f | 0x80 * (n > 0x7f)]) + (varint(n >> 7) if n > 0x7f else b'')
            out = b''
            for number, value in pairs:
                if isinstance(value, int):
                    out += varint(number << 3) + varint(value)
                else:
                    value = value.encode() if isinstance(value, str) else value
                    out += varint(number << 3 | 2) + varint(len(value)) + value
            return out

        def call(steps, model, label, rid, usage, latency=(4, 900_000_000, 2, 100_000_000)):
            labels = [(20, pb((1, 'request_id'), (2, rid)))] if rid else []
            return pb((1, pb((3, 1468), (4, pb(*usage)), (11, pb((1, latency[0]), (2, latency[1]))),
                             (12, pb((1, latency[2]), (2, latency[3]))), (19, model), (21, label), *labels)),
                      (2, b''.join(bytes([s]) for s in steps)), (8, 'SECRET prompt text'))

        rid = 'f5272358-dfb3-4821-a809-6fc6bf0caf9f-'
        after = int(collector.CUTOVER) + 60
        database = self.token.parent / 'conversations/06094a29-01ea-496c-9d21-b6cac185d028.db'
        database.parent.mkdir()
        with sqlite3.connect(database) as con:
            con.execute('CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, metadata blob, step_payload blob)')
            con.execute('CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob)')
            con.executemany('INSERT INTO steps VALUES (?, ?, ?, ?)', [
                (1, 132, pb((1, pb((1, after - 1)))), b'SECRET'),
                (2, 15, pb((1, pb((1, after), (2, 36955727))), (9, pb((3, 1)))), b'SECRET'),
                (4, 15, pb((1, pb((1, after + 9))), (9, pb((3, 1)))), b'SECRET'),
                (5, 15, pb((1, pb((1, int(collector.CUTOVER) - 1))), (9, pb((3, 1)))), b'SECRET')])
            con.executemany('INSERT INTO gen_metadata (data) VALUES (?)', [(row,) for row in (
                call([1, 2], 'gemini-4-neon', 'Gemini 4 Neon (XHigh)', rid + '0',
                     [(1, 1468), (2, 3647), (3, 311), (5, 12551), (9, 115), (10, 196)]),
                call([4], 'gemini-3.1-flash-lite', 'Gemini 3.1 Flash Lite', rid + '1', [(2, 2400), (3, 6), (10, 6)]),
                call([5], 'gemini-4-neon', 'Gemini 4 Neon (High)', rid + '2', [(2, 1), (3, 1)]),  # Before the cutover.
                call([6], 'gemini-4-neon', 'Gemini 4 Neon (High)', rid + '3', [(2, 1), (3, 1)]),  # Its step is gone.
                call([4], '', '', rid + '4', [(1, 1468)]),  # A failed call: no model or usage.
                call([4], 'gemini-4-neon', '', None, [(2, 1), (3, 1)]),  # No request id.
                b'\x0a\xff')])
        output = self.root / 'watch/antigravity-requests.json'
        records = collector.collect_requests(output, now=after)
        self.assertEqual(json.loads(output.read_text()), records)
        self.assertEqual(oct(output.stat().st_mode & 0o777), '0o640')
        self.assertNotIn('SECRET', output.read_text())
        self.assertEqual(records, [
            {'timestamp': dt.datetime.fromtimestamp(after, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.036955727Z'),
             'provider': 'antigravity', 'auth_index': 'antigravity', 'failed': False, 'request_id': rid + '0',
             'model': 'gemini-4-neon-xhigh', 'latency_ms': 7000,
             'tokens': {'input_tokens': 16198, 'cached_tokens': 12551, 'cache_read_tokens': 12551,
                        'cache_creation_tokens': 0, 'output_tokens': 196, 'reasoning_tokens': 115, 'total_tokens': 16509}},
            {'timestamp': dt.datetime.fromtimestamp(after + 9, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000000000Z'),
             'provider': 'antigravity', 'auth_index': 'antigravity', 'failed': False, 'request_id': rid + '1',
             'model': 'gemini-3.1-flash-lite', 'latency_ms': 7000,
             'tokens': {'input_tokens': 2400, 'cached_tokens': 0, 'cache_read_tokens': 0,
                        'cache_creation_tokens': 0, 'output_tokens': 6, 'reasoning_tokens': 0, 'total_tokens': 2406}}])
        # A week later, nothing new is in the window.
        self.assertEqual(collector.collect_requests(output, now=after + 8 * 86400), [])

    def test_dashboard_reads_only_the_sanitized_snapshot(self):
        self.snapshot.write_text(json.dumps({'status': 'ok', 'error': None, 'measured_at': '2026-12-08T10:00:00+00:00',
            'cli_version': '1.5.26', 'email': 'person@example.com', 'windows': [
                {'group': 'Gemini Models', 'window': '5h', 'used': 1.44, 'remaining': 98.56, 'resets_at': 1796741775.0},
                {'group': 'Gemini Models', 'window': 'weekly', 'used': 120, 'resets_at': 0},
                {'group': 'Bad <b>', 'window': '5h', 'used': 1}, {'group': 'G', 'window': 'daily', 'used': 1},
                {'group': 'G', 'window': '5h', 'used': '1'}]}))
        with patch.object(app, 'CLAUDE_USAGE', self.snapshot.with_name('claude.json')):
            account = app.antigravity_group()['accounts'][0]
            self.assertEqual([(w['label'], w['kind'], w['slot'], w['used'], w['used_pct'], w['seconds'], w['resets_at'])
                              for w in account['windows']], [
                ('Gemini Models · 5-hour', 'five_hour', 'Gemini Models:5h', 1.44, 1.44, 18000, 1796741775.0),
                ('Gemini Models · Weekly', 'seven_day', 'Gemini Models:weekly', 100, 100, 604800, None)])
            self.assertEqual((account['usage_status'], account['error'], account['fresh_until'], account['watch_only'], account['auth_index']),
                             ('ok', None, '2026-12-08T10:25:00+00:00', True, 'antigravity'))
            self.assertNotIn('person@example.com', json.dumps(account))
            groups = app.provider_groups({'inventory': []}, [])
            self.assertEqual([(g['id'], g['accent'], g['routable']) for g in groups], [('antigravity', 'gemini', False)])
            old = {'inventory': [dict(type='antigravity', name='old.json', auth_index='x')]}
            groups = app.provider_groups(old, [])
            self.assertEqual([g['id'] for g in groups], ['antigravity'])
            self.assertTrue(groups[0]['watch_only'])
            self.assertEqual([a['key'] for a in groups[0]['accounts']], ['antigravity', 'old.json'])
            self.assertTrue(groups[0]['accounts'][1]['routing_enabled'])
            self.assertEqual(len(old['inventory']), 1)
            for error, shown in (('not_signed_in', 'not_signed_in'), ('<script>', None)):
                self.snapshot.write_text(json.dumps({'status': 'error', 'error': error, 'windows': []}))
                account = app.antigravity_group()['accounts'][0]
                self.assertEqual((account['error'], account['usage_status'], account['active']), (shown, 'error', False))
                if error == 'not_signed_in':
                    self.assertEqual([a['key'] for a in app.provider_groups(old, [])[0]['accounts']], ['old.json'])
            self.snapshot.unlink()
            self.assertIsNone(app.antigravity_group())


if __name__ == '__main__':
    unittest.main()
