"""Informational quota notice: states, privacy, read-only endpoint and shadow comparison."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import availability
import quota_notice as q
import routing_policy
import usage_adapters

spec = importlib.util.spec_from_file_location('dashboard', Path(__file__).resolve().parents[1] / 'dashboard/server.py')
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

NOW = 1800000000
CODEX = ('first@example.test', 'second@example.test')
CLAUDE = ('third@example.test', 'fourth@example.test')


def codex(email, remaining=50, credits=False, checked=NOW):
    account = dict(key=email + '.json', id=email, email=email, provider='codex', active=True, disabled=False,
                   auth_state='authenticated', quota_checked_at=usage_adapters.stamp(checked), quota_error=None,
                   windows=[dict(label='Weekly', seconds=604800, remaining=remaining, resets_at=NOW + 3600)],
                   credit_spending=dict(enabled=credits, paused=None),
                   usage_credits=dict(balance=12.5, unlimited=False, limit_reached=False) if credits else None)
    account['availability'] = availability.classify({}, account, NOW)
    return account


def overview(codex_accounts=(), claude_remaining=(), checked=NOW):
    inventory = [dict(type='codex', name=a['key'], auth_index=a['id'], email=a['email']) for a in codex_accounts]
    inventory += [dict(type='claude', name=f'claude-{i}.json', auth_index=f'claude-{i}', email=email)
                  for i, (email, _) in enumerate(zip(CLAUDE, claude_remaining))]
    claude_rows = [dict(r, key=r['name']) for r in inventory if r['type'] == 'claude']
    watched = [{'id': 'claude' if i == 0 else 'claude-b', 'provider': 'claude', 'email': email, 'status': 'ok',
                'checked_at': usage_adapters.stamp(NOW - 30 * (i + 1)),
                'windows': [{'kind': 'seven_day', 'remaining': remaining, 'resets_at': NOW + 100000}]}
               for i, (email, remaining) in enumerate(zip(CLAUDE, claude_remaining))]
    return {'gateway': dict(online=True, checked_at=usage_adapters.stamp(checked), accounts=list(codex_accounts),
                            claude_accounts=claude_rows, inventory=inventory), 'watch_accounts': watched}


class NoticeTests(unittest.TestCase):
    def states(self, data, now=NOW):
        result = q.notice(data, now, 'desk')
        self.assertFalse(any(e in json.dumps(result) for e in CODEX + CLAUDE))
        return {p: result['providers'][p] for p in q.PROVIDERS}

    def test_each_provider_reports_its_own_state_from_the_cached_snapshot(self):
        data = overview([codex(CODEX[0], checked=NOW - 40), codex(CODEX[1], remaining=0)], (0, 0))
        states = self.states(data)
        self.assertEqual(states['codex'], dict(state='included', observed_at=usage_adapters.stamp(NOW - 40), age_seconds=40))
        self.assertEqual(states['claude'], dict(state='none', reason='no_allowance',
                                                observed_at=usage_adapters.stamp(NOW - 60), age_seconds=60))
        result = q.notice(data, NOW + 5, 'desk')
        self.assertEqual((result['mode'], result['machine'], result['snapshot_age_seconds']), ('informational', 'desk', 5))

    def test_credit_only_no_accounts_and_uncertain_states(self):
        paid = overview([codex(CODEX[0], remaining=0), codex(CODEX[1], remaining=0, credits=True)], (40,))
        self.assertEqual(self.states(paid)['codex']['state'], 'credit_only')
        mixed = overview([codex(CODEX[0]), codex(CODEX[1], remaining=0, credits=True)])
        self.assertEqual(self.states(mixed)['codex']['state'], 'included')
        self.assertEqual(self.states(overview())['codex'], dict(state='none', reason='no_accounts'))
        unread = overview([codex(CODEX[0])], (40,))
        unread['watch_accounts'] = []  # A Claude account without any reading.
        unread['gateway']['inventory'][0]['auth_index'] = 'signed-in-again'  # Cached Codex reading is for the old file.
        self.assertEqual(self.states(unread), {p: dict(state='uncertain', reason='stale_or_missing') for p in q.PROVIDERS})
        signed_out = codex(CODEX[0])
        signed_out['auth_state'] = 'sign_in_required'
        signed_out['availability'] = availability.classify({}, signed_out, NOW)
        self.assertEqual(self.states(overview([signed_out]))['codex']['reason'], 'no_usable_account')
        offline = overview([codex(CODEX[0])], (40,))
        offline['gateway']['online'] = False
        self.assertEqual({s['reason'] for s in self.states(offline).values()}, {'unavailable'})
        stale = overview([codex(CODEX[0])], (40,), checked=NOW - 181)
        self.assertEqual({s['state'] for s in self.states(stale).values()}, {'uncertain'})
        self.assertEqual(self.states(stale)['codex']['reason'], 'stale_or_missing')
        errors = ((routing_policy.ResetHold('waiting for first@example.test'), 'reset_pending'),
                  (routing_policy.DataHold('stale quota data for first@example.test'), 'stale_or_missing'),
                  (KeyError('email'), 'unreadable'))
        for error, reason in errors:
            with patch.object(routing_policy, 'eligible_accounts', side_effect=error):
                self.assertEqual(self.states(paid)['claude'], dict(state='uncertain', reason=reason))


class ShadowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.shadow = q.Shadow(Path(directory.name) / 'quota-notice')

    def summary(self, codex_state, claude_state='included'):
        return {'providers': {'codex': {'state': codex_state, 'reason': 'no_allowance', 'observed_at': 'x', 'age_seconds': 9},
                              'claude': {'state': claude_state}}}

    def test_samples_once_a_minute_privately_and_keeps_two_weeks(self):
        self.assertTrue(self.shadow.claim(NOW))
        self.assertFalse(self.shadow.claim(NOW + 59))
        self.shadow.record(self.summary('none'), NOW, 1.23456)
        self.assertTrue(self.shadow.claim(NOW + 60))
        path = next(self.shadow.directory.glob('*.jsonl'))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.shadow.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(path.read_text()), {'at': usage_adapters.stamp(NOW), 'compute_ms': 1.235, 'states': {
            'codex': {'state': 'none', 'reason': 'no_allowance', 'age_seconds': 9}, 'claude': {'state': 'included'}}})
        old = self.shadow.directory / '2000-01-01.jsonl'
        old.write_text('not json\n')
        with path.open('a') as stream:
            stream.write('{"at": 1}\n')
        self.shadow.pruned = None
        self.shadow.record(self.summary('included'), NOW + 15 * 86400, 2)
        self.assertFalse(old.exists())
        self.assertFalse(path.exists())
        self.assertEqual([s['states'] for s in self.shadow.samples(NOW)], [{'codex': 'included', 'claude': 'included'}])

    def test_report_judges_each_batch_start_against_the_sample_just_before_it(self):
        samples = [dict(at=NOW + t, compute_ms=ms, states=dict(codex=state, claude='uncertain'))
                   for t, ms, state in ((0, 1.0, 'none'), (3000, 2.0, 'included'), (6000, 3.0, 'credit_only'),
                                        (9000, 4.0, 'none'))]
        requests = {'codex': [
            (NOW - 700, False, None),                                   # Started before since: not counted.
            (NOW + 60, True, 'rate_limit'), (NOW + 120, True, 'rate_limit'),  # none, then limited: useful.
            (NOW + 3100, True, 'rate_limit'),                           # included, then only limited: missed.
            (NOW + 6100, False, None), (NOW + 6200, True, 'rate_limit'),  # credit_only, mixed: useful.
            (NOW + 9100, False, None),                                  # none, then served: false alarm.
            (NOW + 12000, True, 'server_error'),                        # Only other failures: unrelated.
            (NOW + 20000, False, None),                                 # No sample within reach.
            (NOW + 29500, True, 'rate_limit')],                         # Still inside its outcome period.
            'claude': [(NOW + 60, False, None)]}
        result = q.report(samples, requests, NOW, NOW + 30000)
        codex = result['providers']['codex']
        self.assertEqual(codex['batches'], 6)
        self.assertEqual(codex['verdicts'], {'useful': 2, 'missed': 1, 'false_alarm': 1, 'unrelated': 1, 'no_sample': 1})
        self.assertEqual(codex['states']['none'], {'limited': 1, 'served': 1})
        self.assertEqual(result['providers']['claude']['verdicts'], {'uncertain': 1})
        self.assertEqual(result['totals']['useful'], 2)
        self.assertEqual(result['compute_ms'], {'p50': 2.0, 'p95': 4.0, 'max': 4.0})


class EndpointTests(unittest.TestCase):
    def handler(self, path, state):
        handler = object.__new__(app.Handler)
        handler.allowed = Mock(return_value=True)
        handler.send = Mock()
        handler.headers = {}
        handler.path = path
        handler.server = Mock(state=state)
        return handler

    def test_notice_reads_only_the_cache_and_names_no_account(self):
        state = app.GatewayState(Mock(), Mock())
        self.addCleanup(state.signins.close)
        data = overview([codex(CODEX[0])], (40, 0))
        state.data.update(data['gateway'])
        state.refresh = Mock(side_effect=AssertionError('refresh'))
        handler = self.handler('/api/quota-notice', state)
        with patch.object(app, 'api', side_effect=AssertionError('gateway call')), \
                patch.object(app, 'watch_accounts', return_value=data['watch_accounts']), \
                patch.object(app, 'billing_records', return_value={}), \
                patch.object(app, 'preference_status', return_value=None), \
                patch.object(app.routing_policy, 'routing_linked', return_value=True), \
                patch.object(app.time, 'time', return_value=NOW), \
                patch.object(app.socket, 'gethostname', return_value='desk'):
            handler.do_GET()
        status, body = handler.send.call_args.args
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual({p: s['state'] for p, s in result['providers'].items()}, {'codex': 'included', 'claude': 'included'})
        self.assertEqual(result['machine'], 'desk')
        self.assertFalse(any(e in body.decode() for e in CODEX + CLAUDE))

    def test_shadow_report_counts_subscription_batches_only(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = Path(directory.name) / 'usage.sqlite3'
        con = sqlite3.connect(db)
        con.execute('CREATE TABLE usage (timestamp TEXT, provider TEXT, auth_index TEXT, failed INTEGER, failure_kind TEXT)')
        rows = [(NOW - 2000, 'codex', 'codex-0', 1, 'rate_limit'), (NOW - 2000, 'codex', 'key-1', 0, None),
                (NOW - 2000, 'antigravity', 'g', 0, None), (NOW - 2000, '', 'codex-1', 1, 'rate_limit')]
        con.executemany('INSERT INTO usage VALUES (?, ?, ?, ?, ?)',
                        [(usage_adapters.stamp(t), p, a, f, k) for t, p, a, f, k in rows])
        con.commit()
        con.close()
        shadow = q.Shadow(Path(directory.name) / 'quota-notice')
        shadow.record({'providers': {'codex': {'state': 'none'}, 'claude': {'state': 'included'}}}, NOW - 2050, 1)
        state = Mock(quota_shadow=shadow)
        state.snapshot.return_value = {'api_key_accounts': [{'auth_index': 'key-1'}]}
        handler = self.handler('/api/quota-notice/shadow?days=1', state)
        # The db default was bound at import, so pass the test database explicitly.
        original = app.quota_notice_requests
        with patch.object(app.time, 'time', return_value=NOW), \
                patch.object(app, 'quota_notice_requests', side_effect=lambda since, gateway: original(since, gateway, db)):
            handler.do_GET()
        status, body = handler.send.call_args.args
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result['providers']['codex']['verdicts'], {'useful': 1})
        self.assertEqual(result['samples'], 1)
        for bad in ('days=0', 'days=15', 'days=x', 'days=1&days=2'):
            handler = self.handler('/api/quota-notice/shadow?' + bad, state)
            handler.do_GET()
            self.assertEqual(handler.send.call_args.args[0], 400)
        state.quota_shadow = None
        handler = self.handler('/api/quota-notice/shadow', state)
        handler.do_GET()
        self.assertEqual(handler.send.call_args.args[0], 503)


if __name__ == '__main__':
    unittest.main()
