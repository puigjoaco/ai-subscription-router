"""Paid Codex allowance remains usable after subscription windows run out."""
import contextlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import account_access
import availability
import operations
import providers
import routing_policy
import server
import usage_adapters

NOW = 1800000000


class OnCreditsTests(unittest.TestCase):
    def account(self, email='first@example.test'):
        account = dict(key=email + '.json', id=email, email=email, provider='codex',
                       active=True, disabled=False, auth_state='authenticated',
                       quota_checked_at=usage_adapters.stamp(NOW), quota_error=None,
                       windows=[dict(label='Weekly', seconds=604800, remaining=0, resets_at=NOW + 3600)],
                       credit_spending=dict(enabled=True, paused=None),
                       usage_credits=dict(balance=12.5, unlimited=False, limit_reached=False))
        account['availability'] = availability.classify({}, account, NOW)
        return account

    def gateway(self, *accounts):
        return dict(online=True, checked_at=usage_adapters.stamp(NOW), accounts=list(accounts),
                    inventory=[dict(type='codex', name=a['key'], auth_index=a['id'], email=a['email'])
                               for a in accounts])

    def test_state_contract_for_zero_and_rejected_windows(self):
        for window in (dict(remaining=0), dict(remaining=50, status='rejected')):
            for credits in (dict(balance=12.5), dict(unlimited=True, balance=None)):
                with self.subTest(window=window, credits=credits):
                    account = self.account()
                    account['windows'][0].update(window)
                    account['usage_credits'] = credits
                    self.assertEqual(availability.classify({}, account, NOW),
                                     dict(state='on_credits', retry_at=None, scope='account'))

    def test_spending_and_credit_guards_preserve_exhaustion(self):
        changes = [dict(credit_spending=dict(enabled=False, paused=None)),
                   dict(credit_spending=dict(enabled=True, paused={'resets_at': NOW + 3600})),
                   dict(credit_spending=None), dict(credit_spending=dict(enabled=1)),
                   dict(usage_credits=None), dict(usage_credits={}),
                   dict(usage_credits=dict(balance=0)), dict(usage_credits=dict(balance=-1)),
                   dict(usage_credits=dict(balance=True)), dict(usage_credits=dict(balance='12')),
                   dict(usage_credits=dict(balance=float('inf'))),
                   dict(usage_credits=dict(balance=float('nan'))),
                   dict(usage_credits=dict(balance=10 ** 400)),
                   dict(usage_credits=dict(balance=12.5, limit_reached=True)),
                   dict(usage_credits=dict(unlimited=True, limit_reached=True))]
        for change in changes:
            with self.subTest(change=change):
                account = {**self.account(), **change}
                self.assertEqual(availability.classify({}, account, NOW),
                                 dict(state='quota_exhausted', retry_at=NOW + 3600, scope='account'))

    def test_requires_fresh_observation_and_future_spent_reset(self):
        for change in (dict(quota_checked_at=None), dict(quota_checked_at=usage_adapters.stamp(NOW + 1)),
                       dict(quota_checked_at=usage_adapters.stamp(NOW - 9 * 86400)),
                       dict(quota_error='Quota unavailable'), dict(auth_state='unknown'),
                       dict(windows=[dict(remaining=0, resets_at=NOW)]),
                       dict(windows=[dict(remaining=0, resets_at=None)])):
            with self.subTest(change=change):
                self.assertEqual(availability.classify({}, {**self.account(), **change}, NOW)['state'], 'unknown')
        account = self.account()
        account['windows'][0]['remaining'] = 50
        self.assertEqual(availability.classify({}, account, NOW)['state'], 'ready')

    def test_explicit_refusal_and_access_failures_take_precedence(self):
        account = self.account()
        for field in ('type', 'code'):
            record = dict(unavailable=True, next_retry_after=usage_adapters.stamp(NOW + 60),
                          status_message=json.dumps({'error': {field: 'usage_limit_reached'}}))
            self.assertEqual(availability.classify(record, account, NOW),
                             dict(state='quota_exhausted', retry_at=NOW + 60, scope='account'))
        rejected = self.account()
        rejected['windows'][0].update(remaining=50, status='rejected')
        refusal = dict(unavailable=True, next_retry_after=usage_adapters.stamp(NOW + 60),
                       status_message=json.dumps({'error': {'code': 'usage_limit_reached'}}))
        self.assertNotEqual(availability.classify(refusal, rejected, NOW)['state'], 'on_credits')
        cooldown = dict(unavailable=True, cooldowns=[dict(http_status=503, scope='credential',
                                                          retry_at=usage_adapters.stamp(NOW + 60))])
        # A cooldown hides the credits for a moment; a refusal or an empty balance means they do not pay.
        exhausted = dict(state='quota_exhausted', retry_at=NOW + 3600, scope='account')
        self.assertEqual(availability.classify(cooldown, account, NOW), dict(exhausted, cooling=True))
        self.assertEqual(availability.classify(cooldown, dict(account, usage_credits=dict(balance=0)), NOW), exhausted)
        self.assertEqual(availability.classify(dict(disabled=True), account, NOW)['state'], 'disabled')
        self.assertEqual(availability.classify({}, dict(account, auth_state='sign_in_required'), NOW)['state'],
                         'auth_required')

    def test_fetch_and_reconcile_classify_with_current_spending_preference(self):
        account = self.account()
        row = self.gateway(account)['inventory'][0]
        guard = account_access.CreditSpending()
        cache = Mock()
        cache.fetch.return_value = dict(status='ok', auth_state='authenticated',
            checked_at=usage_adapters.stamp(NOW), windows=account['windows'], usage_credits=account['usage_credits'])
        with patch.object(availability.time, 'time', return_value=NOW):
            fetched = server.fetch_account(row, cache=cache, credit_spending=guard)
        self.assertEqual(fetched['availability']['state'], 'on_credits')
        # Turning spending on must also reclassify the forced-read reconciliation path.
        guard.update(row['email'], spend_credits=True, paused=dict(
            access_identity=account_access.identity(row), windows=['weekly'], resets_at=NOW + 3600, since=NOW))
        current = dict(row, disabled=True)
        def call(path, body=None, method=None):
            if path == '/auth-files':
                return {'files': [current.copy()]}
            self.assertEqual((path, method), ('/auth-files/status', 'PATCH'))
            current['disabled'] = body['disabled']
            return {'status': 'ok'}
        with patch.object(availability.time, 'time', return_value=NOW), patch.object(
                routing_policy, 'controller_flock', return_value=contextlib.nullcontext()):
            guard.reconcile(current, fetched, call, server.RequestDeadline())
        self.assertFalse(current['disabled'])
        self.assertEqual(fetched['credit_spending'], dict(enabled=True, paused=None))
        self.assertEqual(fetched['availability']['state'], 'on_credits')

    def test_routing_eligibility_and_automatic_allowance_preference(self):
        paid, included = self.account(), self.account('second@example.test')
        paid['active'] = False  # A generic gateway cooldown is not a proven quota refusal.
        included['windows'][0].update(remaining=50, resets_at=NOW + 7200)
        included['availability'] = availability.classify({}, included, NOW)
        gateway = self.gateway(paid, included)
        self.assertIsNone(routing_policy.ineligible_reason(paid))
        candidates, excluded = routing_policy.eligible_accounts({'gateway': gateway}, NOW)
        self.assertEqual(set(candidates), {paid['email'], included['email']})
        self.assertEqual(excluded, {})
        for mode in ('earliest-weekly-reset', 'highest-remaining-quota'):
            self.assertEqual(routing_policy.choose({'gateway': gateway}, NOW, mode, current=paid['email'])[
                'preferred_email'], included['email'])
        preferred = routing_policy.selected_plan(dict(mode='preferred-account', preferred_email=paid['email']),
                                                {'gateway': gateway}, NOW)
        self.assertEqual(preferred['preferred_email'], paid['email'])
        included['disabled'] = True
        self.assertEqual(routing_policy.choose({'gateway': gateway}, NOW)['preferred_email'], paid['email'])

    def test_routing_still_rejects_expired_or_disabled_observations(self):
        account = self.account()
        account['disabled'] = True
        candidates, excluded = routing_policy.eligible_accounts({'gateway': self.gateway(account)}, NOW)
        self.assertEqual(candidates, {})
        self.assertEqual(excluded, {account['email']: 'disabled'})
        account['disabled'] = False
        account['windows'][0]['resets_at'] = NOW
        with self.assertRaises(routing_policy.DataHold):
            routing_policy.eligible_accounts({'gateway': self.gateway(account)}, NOW)

    def test_pool_and_provider_active_projection(self):
        account = self.account()
        gateway = self.gateway(account)
        self.assertEqual(availability.pool_status(gateway, NOW), dict(state='available', ready=1, total=1))
        other = self.account('second@example.test')
        other['availability']['state'] = 'quota_exhausted'
        self.assertEqual(availability.pool_status(self.gateway(account, other), NOW),
                         dict(state='reduced', ready=1, total=2))
        del account['active']
        public = providers.groups(gateway, [])[0]['accounts'][0]
        self.assertTrue(public['active'])
        self.assertEqual(public['availability']['state'], 'on_credits')
        gateway['checked_at'] = usage_adapters.stamp(NOW - 181)
        self.assertEqual(availability.pool_status(gateway, NOW)['state'], 'unknown')

    def test_operational_health_and_exhaustion_notices(self):
        account = self.account()
        gateway = self.gateway(account)
        self.assertTrue(operations.can_resume(account))
        self.assertTrue(operations.can_serve(account, gateway, NOW))
        self.assertEqual(operations.account_health(account, gateway, NOW), 'healthy')
        self.assertEqual(operations.exhaustion_candidates({account['email']: account}, gateway, NOW), {})
        exhausted = self.account('second@example.test')
        exhausted['availability']['state'] = 'quota_exhausted'
        gateway = self.gateway(account, exhausted)
        notices = operations.exhaustion_candidates({a['email']: a for a in gateway['accounts']}, gateway, NOW)
        self.assertEqual(len(notices), 1)
        notice = next(iter(notices.values()))
        self.assertEqual(notice['message'], 'Weekly limit reached · using the other account')
        self.assertEqual(notice['urgency'], 'normal')
        self.assertEqual([a['label'] for a in notice['accounts']], [exhausted['email']])
        account['windows'][0]['resets_at'] = NOW
        self.assertFalse(operations.can_serve(account, gateway, NOW))

    def test_last_ready_account_check_counts_credits(self):
        account = self.account()
        gateway = self.gateway(account)
        with patch.object(server, 'fetch_account', return_value=account):
            self.assertTrue(server.GatewayState.other_ready_accounts(
                gateway['inventory'], 'codex', 'removed.json', Mock()))

    def test_existing_exhaustion_notice_clears_when_credits_become_usable(self):
        for count in (1, 2):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                accounts = [self.account(f'account-{i}@example.test') for i in range(count)]
                gateway = self.gateway(*accounts)
                for account in accounts:
                    account['availability']['state'] = 'quota_exhausted'
                store = operations.NoticeStore(Path(directory) / 'notices.json', Path(directory))
                store.update(gateway, NOW)
                self.assertTrue(any(n['kind'] in ('weekly_exhausted', 'pool_exhausted')
                                    for n in store.view()['items']))
                for account in accounts:
                    account['availability'] = availability.classify({}, account, NOW)
                store.update(gateway, NOW)
                self.assertFalse(any(n['kind'] in ('weekly_exhausted', 'pool_exhausted')
                                     for n in store.view()['items']))


if __name__ == '__main__':
    unittest.main()
