import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('router_quota', ROOT / 'scripts/router-quota.py')
quota = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quota)

NOW = 1798207200
READ = '2026-12-25T13:50:00+00:00'  # Ten minutes before NOW.


def window(label, left, reset, **extra):
    return dict(label=label, remaining=left, resets_at=reset, measured_at=READ, **extra)


def account(key, state='ready', windows=(), **extra):
    email = key.split('.')[0] + '@example.test'
    return dict(key=key, label=email, email=email, name=email, id='id-' + key, auth_index='auth-' + key,
                plan='Pro 100', availability=dict(state=state, scope='account'), windows=list(windows), **extra)


def overview():
    weekly, later = NOW + 7 * 3600 + 120, NOW + 90000
    groups = [
        dict(id='codex', name='Codex', accounts=[
            account('b.json', 'on_credits', [window('Weekly', 0, later)], usage_credits=dict(balance=12345.6)),
            account('a.json', 'quota_exhausted', [window('Weekly', 0, later)], usage_credits=dict(balance=5)),
            # The router disables a spent account in the gateway while another one has included allowance.
            account('c.json', 'paused', disabled=True, credit_spending=dict(enabled=True), usage_credits=dict(balance=7)),
            account('d.json', 'paused', disabled=True, credit_spending=dict(enabled=False), usage_credits=dict(balance=7))]),
        dict(id='claude', name='Claude', accounts=[
            # The gateway still calls these two ready and unavailable; the dashboard's health knows better.
            account('c.json', windows=[window('Weekly · all models', 0.0, weekly)]),
            account('d.json', 'provider_unavailable'),
            account('e.json', windows=[window('5-hour limit', 40, NOW - 60), window('Weekly · Fable', 0, weekly)]),
            account('f.json', routing_enabled=False),
            account('g.json', routing_draining=True)]),
        dict(id='antigravity', name='Antigravity', accounts=[
            account('f.json', 'unknown', [window('Gemini Models · Weekly', 33.3333, None)], watch_only=True, plan_source=None)]),
        dict(id='other', name='Other', accounts=[account('g.json', 'unknown', error='not_signed_in')])]
    cooling = [account('e.json', 'rate_limited'), account('f.json', 'rate_limited', quota_error='http_500'),
               account('j.json', 'rate_limited')]
    for item in cooling:
        item['availability']['scope'] = 'model'
    groups[0]['accounts'] += cooling + [
        account('g.json', 'quota_exhausted', credit_spending=dict(enabled=True), usage_credits=dict(balance=8)),
        account('h.json', 'quota_exhausted', credit_spending=dict(enabled=False), usage_credits=dict(balance=8)),
        account('i.json', 'quota_exhausted', credit_spending=dict(enabled=True), usage_credits=dict(balance=8, limit_reached=True))]
    known = {('claude', 'c.json'): 'limited', ('claude', 'd.json'): 'sign_in_required',
             # A cooldown can also mark the whole account unavailable.
             ('codex', 'a.json'): 'limited', ('codex', 'g.json'): 'unavailable', ('codex', 'h.json'): 'unavailable',
             ('codex', 'j.json'): 'stale'}
    health = [dict(provider=g['id'], key=a['key'], email=a['email'], status=known.get((g['id'], a['key']), 'healthy'))
              for g in groups for a in g['accounts']]
    order = {g['id']: sorted(a['key'] for a in g['accounts']) for g in groups}
    return dict(gateway=dict(online=True), providers=groups, health=dict(accounts=health), layout=dict(accounts=order))


class RouterQuotaTests(unittest.TestCase):
    def test_rows_follow_the_card_order_and_say_what_still_serves(self):
        rows = quota.rows(overview(), NOW)
        self.assertEqual([(r['account'], r['limit'], r['left_percent'], r['status'], r['credits']) for r in rows], [
            ('Codex 1', 'Weekly', 0, 'out', None),
            ('Codex 2', 'Weekly', 0, 'on credits', 12345.6),
            ('Codex 3', None, None, 'credits on standby', 7),
            ('Codex 4', None, None, 'out', None),
            ('Codex 5', None, None, 'ready, some models cooling down', None),
            ('Codex 6', None, None, 'rate limited on some models', None),
            ('Codex 7', None, None, 'on credits, cooling down', 8),
            ('Codex 8', None, None, 'out', None),
            ('Codex 9', None, None, 'out', None),
            ('Codex 10', None, None, 'rate limited on some models', None),
            ('Claude 1', 'Weekly · all models', 0.0, 'out', None),
            ('Claude 2', None, None, 'sign in required', None),
            # The 5-hour reading predates its reset, and a spent model limit leaves the account serving.
            ('Claude 3', '5-hour limit', None, 'ready', None),
            ('Claude 3', 'Weekly · Fable', 0, 'ready', None),
            ('Claude 4', None, None, 'off', None),
            ('Claude 5', None, None, 'off', None),
            ('Antigravity 1', 'Gemini Models · Weekly', 33.3333, None, None)])

    def test_output_names_no_account_and_shows_percent_reset_and_credits(self):
        for flag in ([], ['--json']):
            with self.subTest(flag=flag):
                out = io.StringIO()
                body = io.BytesIO(json.dumps(overview()).encode())
                with patch.object(quota, 'urlopen', return_value=body) as call, patch.object(quota.time, 'time', return_value=NOW), \
                        patch('sys.argv', ['router-quota', *flag]), contextlib.redirect_stdout(out):
                    quota.main()
                request = call.call_args.args[0]
                self.assertEqual((request.get_method(), request.full_url), ('GET', quota.URL + '2026-12-25T14:00:00Z'))
                self.assertEqual(request.get_header('X-router-request'), '1')
                text = out.getvalue()
                for secret in ('example.test', '.json', 'id-', 'auth-'):
                    self.assertNotIn(secret, text)
                if not flag:
                    lines = text.splitlines()
                    self.assertRegex(lines[2], r'^Codex 2 +Pro 100 +Weekly +0% +\S+ \S+ \(in 1d 1h\) +10m ago +on credits \(12,346 left\)$')
                    self.assertRegex(lines[11], r'0% +\S+ \S+ \(in 7h 2m\) +10m ago +out$')
                    self.assertRegex(lines[13], r'\? +due, waiting for a new reading +10m ago +ready$')
                    self.assertRegex(lines[-1], r'33\.3% +- +10m ago +-$')

    def test_a_silent_dashboard_ends_with_a_plain_message(self):
        with patch.object(quota, 'urlopen', side_effect=ConnectionRefusedError()), patch('sys.argv', ['router-quota']):
            with self.assertRaisesRegex(SystemExit, 'did not answer'):
                quota.main()


if __name__ == '__main__':
    unittest.main()
