"""Synthetic usage budgets and HTTP contracts; all transports are mocked."""
import copy
import importlib.util
import io
import json
from pathlib import Path
import sys
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dashboard'))
import providers
import server
import usage_adapters as usage
import subscriptions
import claude_warnings

spec = importlib.util.spec_from_file_location('refresh_collector', ROOT / 'scripts/collect-claude-usage.py')
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
NOW = 1800000000


def account(provider='claude', suffix='a'):
    return dict(type=provider, name=provider + '-' + suffix + '.json', auth_index=provider + '-' + suffix,
                email=suffix + '@example.test', status='active', disabled=False)


def claude_body(used=15, reset=NOW + 600, weekly_used=25, weekly_reset=NOW + 3000):
    return dict(five_hour=dict(utilization=used, resets_at=usage.stamp(reset)),
                seven_day=dict(utilization=weekly_used, resets_at=usage.stamp(weekly_reset)))


def codex_body(used=100, reset=NOW + 600, secondary_used=20, secondary_reset=NOW + 9000):
    return dict(plan_type='plus', rate_limit=dict(
        primary_window=dict(used_percent=used, reset_at=reset, limit_window_seconds=18000),
        secondary_window=dict(used_percent=secondary_used, reset_at=secondary_reset, limit_window_seconds=604800)))


class GatewayBudgetTests(unittest.TestCase):
    def setUp(self):
        self.elapsed = 0
        self.cache = usage.UsageCache(clock=lambda: self.elapsed, wall_clock=lambda: NOW + self.elapsed,
                                      jitter=lambda: 0, daily_jitter=lambda: 0)
        self.call = Mock(return_value=dict(status_code=200, body=claude_body(100)))

    def test_failures_back_off_to_daily_for_both_gateway_providers(self):
        for provider in ('claude', 'codex'):
            cache = usage.UsageCache(clock=lambda: self.elapsed, wall_clock=lambda: NOW + self.elapsed,
                                     jitter=lambda: 0, daily_jitter=lambda: 0)
            failed = Mock(return_value=dict(status_code=503))
            for attempt in range(11):
                before = self.elapsed
                cache.fetch(account(provider), failed)
                due = cache.entries[(provider, provider + '-a')]['due']
                self.assertEqual(due - before, min(86400, 300 * 2 ** attempt))
                self.elapsed = due
            self.assertEqual(failed.call_count, 11)

    def test_a_new_sign_in_does_not_inherit_the_old_credentials_backoff(self):
        def cache_after(row, response, reads):
            cache = usage.UsageCache(clock=lambda: self.elapsed, wall_clock=lambda: NOW + self.elapsed,
                                     jitter=lambda: 0, daily_jitter=lambda: 0)
            for _ in range(reads):  # signed out: every read of the old credential fails
                self.elapsed = max(self.elapsed, cache.entries.get((provider, row['auth_index']), {}).get('due', 0))
                cache.fetch(row, Mock(return_value=response))
            self.elapsed += 60
            cache.signed_in(row)
            return cache
        for provider, body in (('claude', claude_body(reset=NOW + 900000)), ('codex', codex_body(20, reset=NOW + 900000))):
            with self.subTest(provider):
                row, good = account(provider), Mock(return_value=dict(status_code=200, body=body))
                cache = cache_after(row, dict(status_code=401), 7)
                cache.fetch(row, Mock(return_value=dict(status_code=503)))  # the new credential's first read fails
                self.assertEqual(cache.fetch(row, good)['status'], 'error')
                self.elapsed += 300
                self.assertEqual(cache.fetch(row, good)['status'], 'ok')
                # A local hour after a 429 is dropped; the provider's own Retry-After is not.
                self.assertEqual(cache_after(row, dict(status_code=429), 1).fetch(row, good)['status'], 'ok')
                cache = cache_after(row, dict(status_code=429, header={'Retry-After': ['600']}), 1)
                self.assertEqual(cache.fetch(row, good)['status'], 'error')
                self.elapsed += 600
                self.assertEqual(cache.fetch(row, good)['status'], 'ok')

    def test_latest_exhausted_primary_reset_without_hourly_cap(self):
        for body, delay in ((claude_body(100), 660),
                            (claude_body(100, reset=NOW + 10), 70),
                            (claude_body(100, weekly_used=100), 3060),
                            (claude_body(100, weekly_used=100, weekly_reset=NOW + 9000), 9060)):
            cache = usage.UsageCache(clock=lambda: self.elapsed, wall_clock=lambda: NOW + self.elapsed,
                                     jitter=lambda: 30)
            self.call.return_value['body'] = body
            cache.fetch(account(), self.call)
            self.assertEqual(cache.entries[('claude', 'claude-a')]['due'], delay)
        self.assertIsNone(usage.exhausted_delay([
            dict(kind='weekly_model', used=100, resets_at=NOW + 9000),
            dict(kind='five_hour', used=100, resets_at=None),
            dict(kind='seven_day', used=100, resets_at=NOW)], NOW))

    def test_exhausted_claude_account_is_read_every_fifteen_minutes_and_just_after_its_reset(self):
        self.call.return_value['body'] = claude_body(100, reset=NOW + 9000, weekly_reset=NOW + 90000)
        turned_off, off = dict(account(suffix='off'), disabled=True), Mock(return_value=self.call.return_value)
        for self.elapsed in range(0, 9001, 60):
            self.cache.fetch(account(), self.call)
            self.cache.fetch(turned_off, off)
            # No early look from an hour before the reset on, so nothing can replace or delay the read that follows it.
            self.assertEqual(self.call.call_count, 1 + min(self.elapsed, 5399) // 900)
        off.assert_called_once()
        self.elapsed = 9060
        self.call.return_value['body'] = claude_body(10)
        result = self.cache.fetch(account(), self.call)
        self.assertEqual(self.call.call_count, 7)
        self.assertEqual(result['windows'][0]['used'], 10)
        self.assertEqual(self.cache.entries[('claude', 'claude-a')]['due'], 95460)

    def test_xai_credit_exhaustion_with_period_end_uses_same_rule(self):
        self.call.return_value['body'] = dict(config=dict(creditUsagePercent=100,
            currentPeriod=dict(type='weekly', end=usage.stamp(NOW + 900))))
        self.cache.fetch(account('xai'), self.call)
        self.elapsed = 959
        self.cache.fetch(account('xai'), self.call)
        self.call.assert_called_once()
        self.elapsed = 960
        self.cache.fetch(account('xai'), self.call)
        self.assertEqual(self.call.call_count, 2)

    def test_codex_windows_share_budget_and_resume_normal_polling(self):
        row = account('codex')
        self.call.return_value['body'] = codex_body(reset=NOW + 900, secondary_used=100, secondary_reset=NOW + 900)
        original = server.fetch_account(row, call=self.call, cache=self.cache)
        self.assertEqual(self.cache.entries[('codex', 'codex-a')]['due'], 960)
        self.elapsed = 959
        self.assertEqual(server.fetch_account(row, call=self.call, cache=self.cache)['windows'], original['windows'])
        self.call.assert_called_once()
        self.elapsed = 960
        self.call.return_value['body'] = codex_body(used=10)
        server.fetch_account(row, call=self.call, cache=self.cache)
        self.assertEqual(self.cache.entries[('codex', 'codex-a')]['due'], 87360)

    def test_aged_exhausted_gateway_observations_keep_original_time_until_due_plus_grace(self):
        for provider in ('codex', 'claude', 'xai'):
            self.elapsed = 0
            row = account(provider)
            body = (codex_body(reset=NOW + 9000) if provider == 'codex' else
                    claude_body(100, reset=NOW + 9000) if provider == 'claude' else
                    dict(config=dict(creditUsagePercent=100, currentPeriod=dict(
                        type='weekly', end=usage.stamp(NOW + 9000)))))
            call = Mock(return_value=dict(status_code=200, body=body))
            view = (server.fetch_account(row, call=call, cache=self.cache) if provider == 'codex'
                    else self.cache.fetch(row, call))
            grace = 60 if provider == 'codex' else 300
            self.assertEqual(view['fresh_until'], usage.stamp(NOW + 9060 + grace))
            self.elapsed = 1800
            cached = self.cache.cached(row)
            self.assertEqual(cached['checked_at'], usage.stamp(NOW))
            self.assertTrue(usage.fresh(cached['checked_at'], NOW + 1800, cached['fresh_until']))
            self.assertFalse(usage.fresh(cached['checked_at'], NOW + 9060 + grace + 1, cached['fresh_until']))
            if provider == 'codex':
                from availability import classify
                self.assertEqual(classify(row, view, NOW + 1800)['state'], 'quota_exhausted')
                self.assertEqual(classify(row, view, NOW + 9060 + grace + 1)['state'], 'unknown')
            call.assert_called_once()

    def test_codex_idle_direct_reads_are_daily_with_jitter(self):
        self.cache.jitter = lambda: 30
        self.call.return_value['body'] = codex_body(used=10, reset=NOW + 90000, secondary_reset=NOW + 90000)
        server.fetch_account(account('codex'), call=self.call, cache=self.cache)
        self.elapsed = 60
        server.fetch_account(account('codex'), call=self.call, cache=self.cache)
        self.assertEqual(self.call.call_count, 1)
        self.elapsed = 3600
        server.fetch_account(account('codex'), call=self.call, cache=self.cache)
        self.assertEqual(self.call.call_count, 1)
        self.elapsed = 86400
        server.fetch_account(account('codex'), call=self.call, cache=self.cache)
        self.assertEqual(self.call.call_count, 2)

    def test_single_exhausted_codex_account_rechecks_at_most_every_fifteen_minutes(self):
        row = account('codex')
        self.call.return_value['body'] = codex_body(reset=NOW+150000, secondary_reset=NOW+500000)
        for self.elapsed in range(0, 86400, 60):
            self.cache.check_codex_refill(row, paused=False)
            server.fetch_account(row, call=self.call, cache=self.cache)
            self.assertEqual(self.call.call_count, 1 + self.elapsed // 900)

    def test_refill_failures_retry_before_old_reset_but_obey_backoff_and_provider_waits(self):
        far = dict(weekly_reset=NOW + 90000)
        for provider, body, pause in (('codex', codex_body, 0), ('claude', lambda *a: claude_body(*a, **far), 1800)):
            for failure, delay in ((dict(status_code=503), 300), (dict(status_code=200, body={}), 300),
                                   (dict(status_code=429), 3600),
                                   (dict(status_code=429, header={'Retry-After': '7200'}), 7200)):
                with self.subTest(provider=provider, failure=failure):
                    self.elapsed, wait = 0, max(delay, pause)  # A missed Claude look doubles its own 15 minutes.
                    cache = usage.UsageCache(clock=lambda: self.elapsed, wall_clock=lambda: NOW + self.elapsed,
                                             jitter=lambda: 0)
                    call = Mock(side_effect=[dict(status_code=200, body=body(100, NOW + 15000)), failure,
                                             dict(status_code=200, body=body(10, NOW + 15000))])
                    def poll(at):
                        self.elapsed = at
                        cache.check_codex_refill(account(provider), paused=False)
                        view = (server.fetch_account(account(provider), call=call, cache=cache) if provider == 'codex'
                                else cache.fetch(account(provider), call))
                        return view['windows'][0]['remaining'], bool(view.get('quota_error') or view.get('error'))
                    self.assertEqual(poll(0), (0, False))
                    self.assertEqual(poll(900), (0, provider == 'codex'))
                    self.assertEqual(poll(900 + wait - 1), (0, provider == 'codex'))
                    self.assertEqual(call.call_count, 2)
                    self.assertEqual(poll(900 + wait), (90, False))
                    self.assertEqual(call.call_count, 3)

    def test_codex_use_that_no_header_reports_is_read_at_most_every_fifteen_minutes(self):
        row = dict(account('codex'), success=0, failed=0)
        self.call.return_value['body'] = codex_body(10, reset=NOW + 150000, secondary_reset=NOW + 500000)
        def poll():
            self.cache.check_codex_refill(row, paused=False)
            server.fetch_account(row, call=self.call, cache=self.cache)
            return self.call.call_count
        for self.elapsed in range(0, 43200, 60):
            row['success'] += 5
            self.assertEqual(poll(), 1 + self.elapsed // 960)  # Due after 900 seconds, on the next one-minute poll.
        # Once idle, a single read settles the last requests.
        busy = self.call.call_count
        self.assertEqual({poll() for self.elapsed in range(43200, 86400, 60)}, {busy + 1})

    def test_codex_refill_tracks_the_endpoint_and_matching_workspace(self):
        row = dict(account('codex'), chatgpt_account_id='first')
        body = codex_body(used=95, reset=NOW + 5000)
        body['rate_limit']['allowed'] = False
        self.call.return_value['body'] = body
        server.fetch_account(row, call=self.call, cache=self.cache, manual=True)
        self.elapsed = 59
        self.cache.check_codex_refill(row, paused=False)
        with self.assertRaises(usage.RefreshError):
            server.fetch_account(row, call=self.call, cache=self.cache, manual=True)
        self.elapsed = 900
        self.cache.check_codex_refill(dict(row, chatgpt_account_id='second'), paused=True)
        server.fetch_account(row, call=self.call, cache=self.cache)
        self.call.assert_called_once()
        self.cache.check_codex_refill(row, paused=False)
        server.fetch_account(row, call=self.call, cache=self.cache)
        self.assertEqual(self.call.call_count, 2)
        self.elapsed = 1799
        row['quota'] = dict(observed_at=usage.stamp(NOW + self.elapsed), signals={
            'X-Codex-Primary-Used-Percent': '100', 'X-Codex-Primary-Window-Minutes': '300',
            'X-Codex-Primary-Reset-At': str(NOW + 5000)})
        view = server.fetch_account(row, call=self.call, cache=self.cache)
        self.assertEqual(view['usage_source'], 'headers')
        self.elapsed = 1800
        self.cache.check_codex_refill(row, paused=False)
        self.call.return_value['body'] = codex_body(used=0, reset=NOW + 5000)
        self.assertEqual(server.fetch_account(row, call=self.call, cache=self.cache)['windows'][0]['remaining'], 100)
        self.assertEqual(self.call.call_count, 3)

    def test_exhausted_last_success_failure_keeps_reset_deadline(self):
        self.cache.jitter = lambda: 30
        self.call.return_value['body'] = claude_body(100, reset=NOW + 90000)
        self.cache.fetch(account(), self.call)
        self.call.return_value = dict(status_code=503, header={})
        for i in range(5):
            self.elapsed = (i + 1) * 60
            self.cache.fetch(account(), self.call, manual=True)
            self.assertEqual(self.cache.entries[('claude', 'claude-a')]['due'], 90060)

    def test_manual_bypasses_exhaustion_and_normal_interval(self):
        self.cache.fetch(account(), self.call)
        self.call.return_value['body'] = claude_body(10)
        self.elapsed = 1
        result = self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(result['windows'][0]['used'], 10)
        with self.assertRaises(usage.RefreshError) as caught:
            self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(caught.exception.payload(), dict(error='rate_limited', retry_at=usage.stamp(NOW + 61)))
        self.elapsed = 61
        self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(self.call.call_count, 3)

    def test_manual_can_bypass_local_429_hour_but_not_retry_after(self):
        self.call.return_value = dict(status_code=429, header={'Retry-After': '120'})
        self.cache.fetch(account(), self.call)
        self.elapsed = 119
        with self.assertRaises(usage.RefreshError) as caught:
            self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(caught.exception.retry_at, usage.stamp(NOW + 120))
        self.elapsed = 120
        self.call.return_value = dict(status_code=200, body=claude_body())
        self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.cache.available(account())['available_at'], usage.stamp(NOW + 180))

    def test_manual_429_sets_another_scheduled_hour_and_manual_floor(self):
        self.call.return_value = dict(status_code=429, header={})
        self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(self.cache.entries[('claude', 'claude-a')]['due'], 3600)
        self.assertEqual(self.cache.available(account())['available_at'], usage.stamp(NOW + 60))
        self.elapsed = 60
        self.cache.fetch(account(), self.call)
        self.call.assert_called_once()
        self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.cache.entries[('claude', 'claude-a')]['due'], 3660)

    def test_long_retry_after_cannot_be_shortened_by_reset_or_exhaustion(self):
        self.cache.fetch(account(), self.call)
        self.elapsed = 660
        self.call.return_value = dict(status_code=429, header={'Retry-After': '7200'})
        self.cache.fetch(account(), self.call)
        self.cache.due_now(account())
        self.cache.fetch(account(), self.call, force=True)
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.cache.available(account())['available_at'], usage.stamp(NOW + 7860))
        self.elapsed = 7859
        self.cache.fetch(account(), self.call)
        self.assertEqual(self.call.call_count, 2)

    def test_outer_429_retry_after_is_enforced_and_not_published(self):
        self.call.side_effect = HTTPError('https://example.test', 429, 'private', {'Retry-After': '7200'}, None)
        self.cache.fetch(account(), self.call)
        with self.assertRaises(usage.RefreshError) as caught:
            self.cache.fetch(account(), self.call, manual=True)
        self.assertEqual(caught.exception.retry_at, usage.stamp(NOW + 7200))
        self.assertNotIn('private', json.dumps(self.cache.cached(account())))
        self.call.side_effect.close()

    def test_inflight_credential_is_busy_and_other_credentials_are_independent(self):
        started, finish = threading.Event(), threading.Event()
        def call(*args):
            started.set()
            if not finish.wait(5):
                raise AssertionError('Test transport did not finish')
            return dict(status_code=200, body=claude_body())
        worker = threading.Thread(target=lambda: self.cache.fetch(account(), call))
        worker.start()
        try:
            self.assertTrue(started.wait(5))
            with self.assertRaises(usage.RefreshError) as caught:
                self.cache.fetch(dict(account(), name='alias.json'), call, manual=True)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, 'busy'))
            self.cache.fetch(account(suffix='b'), self.call, manual=True)
            self.cache.due_now(account())
        finally:
            finish.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        # A redemption concurrent with a read invalidates that attempt's schedule.
        self.assertEqual(self.cache.entries[('claude', 'claude-a')]['due'], 0)

    def test_redemption_during_inflight_429_preserves_the_new_hour_wait(self):
        def call(*args):
            self.cache.due_now(account())
            return dict(status_code=429, header={})
        self.cache.fetch(account(), call, manual=True)
        self.assertEqual(self.cache.entries[('claude', 'claude-a')]['due'], 3600)


class RefreshHTTPTests(unittest.TestCase):
    def test_a_refused_renewal_survives_other_reads_and_signs_out_when_its_token_ends(self):
        claude = next(row for row in self.rows if row['type'] == 'claude')
        refused = dict(files=[dict(auth_index=claude['auth_index'], requires_sign_in=True, access_token_expires_at=usage.stamp(NOW + 3600)),
                              dict(auth_index='codex', requires_sign_in=False, access_token_expires_at=usage.stamp(NOW + 60)),
                              dict(auth_index='unknown', requires_sign_in=True)])
        renewed = dict(files=[dict(refused['files'][0], requires_sign_in=False)])
        listing, api = [refused], server.api

        def call(path, *args, **kwargs):
            if path != '/v8/management/credentials':
                return api(path, *args, **kwargs)
            if isinstance(listing[0], Exception):
                raise listing[0]
            return listing[0]

        def published(seconds):
            with patch.object(server.time, 'time', return_value=NOW + seconds):
                view = self.state.snapshot()
            return ({row['auth_index']: row['sign_in_until'] for row in view['inventory'] if 'sign_in_until' in row},
                    view['claude_accounts'][0].get('auth_state'))

        due = {claude['auth_index']: NOW + 3600}
        with patch.object(server, 'api', call), patch.object(server.routing_policy, 'reconcile'):
            self.state._fetch()
            self.assertEqual(published(0), (due, None))
            self.state.refresh_usage('claude', claude['name'])  # Publishes the accounts by itself.
            self.assertEqual(published(0), (due, None))
            for failure in (OSError(), dict(files=None), dict()):
                listing[0] = failure
                self.state._fetch()
                self.assertTrue(self.state.data['online'])
                self.assertEqual(published(3600), (due, 'sign_in_required'))
            listing[0] = renewed
            self.state._fetch()
            self.assertEqual(published(3600), ({}, None))

    def test_a_claude_sign_in_that_expired_offline_is_renewed_as_soon_as_the_network_is_back(self):
        codex, claude, api = self.rows[0], self.rows[1], server.api
        renewals, network, during = [], [False], []
        listed = dict(type='claude', name=claude['name'], auth_index=claude['auth_index'], requires_sign_in=False)
        other = dict(type='codex', name=codex['name'], auth_index=codex['auth_index'], requires_sign_in=False,
                     access_token_expires_at=usage.stamp(NOW - 60), refresh_error=dict(http_status=0))

        def expire(http_status=0, **row):
            listed.update(access_token_expires_at=usage.stamp(NOW - 60), refresh_error=dict(http_status=http_status))
            claude.update(dict(status='error', status_message='token expired', unavailable=True), **row)

        def call(path, body=None, **kwargs):
            if path == '/config':  # The notices look every ten seconds, also before a poll has published its accounts.
                during.append(outage())
            if path == '/v8/management/credentials':
                return dict(files=copy.deepcopy([listed, other]))
            if path == '/v8/management/credentials/refresh':
                renewals.append(body)
                if not network[0]:
                    raise HTTPError('http://127.0.0.1', 500, 'offline', {}, None)
                listed.update(refresh_error=None, access_token_expires_at=usage.stamp(NOW + 28800))
                claude.update(status_message='', **({} if claude['disabled'] else dict(status='active', unavailable=False)))
                return dict(ok=True, auth=copy.deepcopy(listed))
            return api(path, body, **kwargs)

        def poll():
            before = len(self.calls)
            self.state._fetch()
            account = self.state.snapshot()['claude_accounts'][0]
            return (account['runtime_available'], account['waiting_for_network'],
                    [c['auth_index'] for c in self.calls[before:]].count(claude['auth_index']))

        outage = lambda: self.state.snapshot()['claude_warnings']['out'] is not None
        with patch.object(server, 'api', call), patch.object(server.routing_policy, 'reconcile'), \
                patch.object(server.time, 'time', side_effect=lambda: NOW + self.elapsed), \
                patch.object(server, 'utcnow', side_effect=lambda: usage.stamp(NOW + self.elapsed)):
            expire()
            self.assertEqual((poll(), poll(), outage()), ((False, True, 0), (False, True, 0), False))
            self.assertEqual(self.post('claude'), (503, {'error': 'usage_unavailable'}))
            self.assertEqual(renewals, [dict(name=claude['name'], auth_index=claude['auth_index'])] * 3)
            # The gateway's own try is still hanging, or the account is turned off: its message says something else.
            for row in (dict(status_message=''), dict(status_message='overloaded_error'),
                        dict(status='disabled', status_message='disabled via management API', disabled=True)):
                expire(**row)
                self.assertEqual((poll()[1:], self.post('claude')[0], outage()), ((True, 0), 503, False))
            claude['disabled'] = False
            expire()
            renewals.clear()
            self.assertEqual(self.profile_calls, [])
            network[0] = True
            self.assertEqual((self.post('codex')[0], outage()), (200, False))
            self.assertEqual((poll(), len(renewals), outage()), ((True, False, 1), 1, False))
            self.assertEqual(self.overview()['claude']['usage_checked_at'], usage.stamp(NOW))
            self.assertEqual((poll(), len(renewals)), ((True, False, 0), 1))
            # With the network up at the first poll, that poll also replaces the reading from before the sleep.
            self.elapsed += 500
            expire()
            self.assertEqual((poll(), len(renewals)), ((True, False, 1), 2))
            self.assertEqual(set(during), {False})
            # An answer from the provider keeps the gateway's own wait, and the account is out meanwhile.
            expire(http_status=503)
            self.assertEqual((poll(), len(renewals), outage()), ((False, False, 0), 2, True))
            # The gateway renews a turned-off account too, so its card can still be refreshed.
            self.elapsed += 60
            expire(status='disabled', status_message='disabled', disabled=True)
            self.assertEqual((self.post('claude'), len(renewals)), ((200, {'ok': True}), 3))

    def test_a_sign_in_that_cannot_be_renewed_is_not_taken_for_one_waiting_for_the_network(self):
        claude, api, self.response = self.rows[1], server.api, dict(status_code=401)
        # Without a refresh token the gateway answers "ok" and changes nothing.
        listed = dict(type='claude', name=claude['name'], auth_index=claude['auth_index'], requires_sign_in=False,
                      access_token_expires_at=usage.stamp(NOW - 60))
        claude.update(status='error', unavailable=True)
        replies = {'/v8/management/credentials': dict(files=[listed]),
                   '/v8/management/credentials/refresh': dict(ok=True, auth=listed)}
        with patch.object(server, 'api', lambda path, *a, **kw: copy.deepcopy(replies[path]) if path in replies else api(path, *a, **kw)), \
                patch.object(server.routing_policy, 'reconcile'), patch.object(server.time, 'time', return_value=NOW):
            for _ in range(3):
                self.state._fetch()
            account = self.state.snapshot()['claude_accounts'][0]
        self.assertEqual((account['waiting_for_network'], account['_gateway_usage']['auth_state']), (False, 'sign_in_required'))
        self.assertEqual([c['auth_index'] for c in self.calls].count(claude['auth_index']), 1)  # and it backs off

    def setUp(self):
        self.elapsed = 0
        self.state = server.GatewayState(Mock(), Mock(), Mock())
        # Billing has its own background budget; this fixture counts usage/profile requests only.
        self.state.codex_billing.refresh = Mock()
        self.addCleanup(self.state.signins.close)
        self.state.access = Mock()
        self.state.access.reconcile.side_effect = lambda rows, *a, **kw: rows
        self.state.fast_modes.views.return_value = {}
        self.state.resets.view.return_value = {}
        self.state.notices.view.return_value = []
        self.state.notices.claude_view.side_effect = lambda gateway, watched: claude_warnings.project(
            gateway, watched, {}, NOW + self.elapsed)
        self.state.usage_cache = usage.UsageCache(clock=lambda: self.elapsed,
            wall_clock=lambda: NOW + self.elapsed, jitter=lambda: 0)
        self.rows = [account(p) for p in ('codex', 'claude', 'xai', 'kimi')]
        self.state.profiles = subscriptions.Profiles(clock=lambda: self.elapsed,
            wall_clock=lambda: NOW + self.elapsed, jitter=lambda: 0)
        self.state.data.update(inventory=providers.inventory_view(self.rows), online=True)
        self.response = dict(status_code=200, body=claude_body())
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.calls = []
        self.profile_calls = []
        def call(path, body=None, **kwargs):
            if path == '/auth-files':
                return dict(files=copy.deepcopy(self.rows))
            if path == '/api-call':
                if body['url'].endswith('/profile'):
                    self.profile_calls.append(body)
                    return dict(status_code=503)
                self.calls.append(body)
                if body['auth_index'].startswith('codex') and self.response.get('status_code') == 200:
                    return dict(status_code=200, body=codex_body())
                if body['auth_index'].startswith('xai') and self.response.get('status_code') == 200:
                    return dict(status_code=200, body=dict(config=dict(monthlyLimit=100, used=10)))
                return copy.deepcopy(self.response)
            raise AssertionError('Unexpected mocked gateway route')
        for obj, name, value in ((server, 'api', call), (server, 'SIGN_INS', Path(state.name) / 'sign-ins.json'),
                                  (server, 'watch_accounts', lambda: []),
                                  (server, 'billing_records', lambda: {}),
                                  (server, 'preference_status', lambda *a, **kw: {}),
                                  (server.routing_policy, 'routing_linked', lambda: False),
                                  (server, 'usage_summary', lambda *a: {}),
                                  (server, 'health', lambda *a, **kw: {})):
            change = patch.object(obj, name, value)
            change.start()
            self.addCleanup(change.stop)

    def post(self, provider='claude', key=None, headers=None, data=None):
        handler = object.__new__(server.Handler)
        handler.path = '/api/accounts/usage/refresh'
        raw = json.dumps(data if data is not None else dict(provider=provider, key=key or account(provider)['name'])).encode()
        handler.headers = {'Host': 'router.localhost', 'X-Router-Request': '1',
            'Content-Type': 'application/json', 'Content-Length': str(len(raw)), **(headers or {})}
        handler.rfile, handler.connection = io.BytesIO(raw), Mock()
        handler.server = SimpleNamespace(state=self.state)
        handler.send = Mock()
        handler.do_POST()
        status, body = handler.send.call_args.args
        return status, json.loads(body)

    def overview(self):
        handler = object.__new__(server.Handler)
        handler.path = '/api/overview'
        handler.headers = {'Host': 'router.localhost', 'X-Router-Request': '1'}
        handler.server = SimpleNamespace(state=self.state)
        handler.send = Mock()
        handler.do_GET()
        status, raw = handler.send.call_args.args
        self.assertEqual(status, 200)
        return {group['id']: group['accounts'][0] for group in json.loads(raw)['providers']}

    def test_read_completes_and_next_overview_contains_new_reading_for_all_readers(self):
        for provider in ('codex', 'claude', 'xai'):
            with self.subTest(provider=provider):
                self.assertEqual(self.post(provider), (200, {'ok': True}))
                card = self.overview()[provider]
                self.assertTrue(card['windows'])
                self.assertEqual(card['usage_checked_at'], usage.stamp(NOW))
                self.assertEqual(card['usage_refresh'], dict(supported=True, available_at=usage.stamp(NOW + 60), **({'usage_available_at': usage.stamp(NOW + 60)} if provider == 'claude' else {})))
        self.assertEqual(len(self.calls), 3)
        self.state.codex_billing.refresh.assert_called_once()
        self.assertEqual(self.overview()['kimi']['usage_refresh'], dict(supported=False, available_at=None))

    def test_codex_card_sign_in_drops_the_backoff_a_redeemed_reset_keeps(self):
        row, signins = self.rows[0], self.state.signins
        def reads(refresh, status):
            self.response, before = dict(status_code=status), len(self.calls)
            refresh(row['auth_index'])
            return len(self.calls) - before
        self.assertEqual(reads(self.state.after_reset, 429), 1)
        self.elapsed += 60
        # A redeemed reset and a routing switch keep the same credential, so they wait.
        self.assertEqual(reads(self.state.after_reset, 200), 0)
        self.assertEqual(reads(self.state.signin_changed, 200), 0)
        self.assertEqual(reads(signins.changed, 429), 1)  # the sign-in's own callback
        signins.outcomes[row['auth_index']] = {'kind': 'signed_in', 'at': signins.clock(),
                                               'identity': server.account_access.identity(row)}
        self.elapsed += 60
        # A reset redeemed minutes after that sign-in must not drop the new wait.
        self.assertEqual(reads(self.state.after_reset, 200), 0)
        self.assertEqual(reads(signins.changed, 200), 1)
        self.assertEqual(self.state.usage_cache.cached(row)['status'], 'ok')

    def test_a_claude_sign_in_keeps_its_date_for_the_notice(self):
        claude, codex = self.rows[1], self.rows[0]
        dates = lambda: {r['name']: r['signed_in_at'] for r in self.state.snapshot()['inventory'] if 'signed_in_at' in r}
        self.assertEqual(dates(), {})
        with patch.object(self.state, 'refresh'):
            for at, row in ((NOW, claude), (NOW + 60, codex), (NOW + 120, claude)):
                with patch.object(server.time, 'time', return_value=at):
                    self.state.accounts_changed(row)
            self.assertEqual(dates(), {claude['name']: NOW + 120})
            self.assertEqual(stat.S_IMODE(server.SIGN_INS.stat().st_mode), 0o600)
            for broken in ('{', '[1]', '{"' + claude['name'] + '": "soon"}'):
                server.SIGN_INS.write_text(broken)
                self.assertEqual(dates(), {})
            # A sign-in still counts when its date cannot be saved.
            with patch.object(server.fast_mode, 'write_json', side_effect=OSError()), self.assertLogs(level='WARNING'):
                self.state.accounts_changed(claude)
            self.assertEqual(self.state.refresh.call_count, 4)

    def test_adding_a_claude_account_again_clears_its_profile_backoff_too(self):
        row, cache, call = self.rows[1], self.state.profiles.cache, Mock(return_value=dict(status_code=401))
        def read():
            before = call.call_count
            self.state.profiles.fetch(row, call, self.state.usage_cache)
            return call.call_count - before
        for _ in range(7):
            self.elapsed = max(self.elapsed, cache.entries.get(('claude', row['auth_index']), {}).get('due', 0))
            self.assertEqual(read(), 1)
        self.elapsed += 300
        self.assertEqual(read(), 0)
        with patch.object(self.state, 'refresh'):
            self.state.accounts_changed(row)
        self.assertEqual(read(), 1)  # at once, and again five minutes after one failure
        self.elapsed += 300
        self.assertEqual(read(), 1)

    def test_antigravity_refresh_waits_for_the_user_collector_and_never_calls_the_gateway(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'CLAUDE_USAGE', Path(folder)/'claude.json'), \
                patch.object(server, 'ANTIGRAVITY_SOCKET') as sock, patch.object(server.socket, 'socket') as connect, \
                patch.object(server, 'ANTIGRAVITY_MANUAL_DUE', 0), patch.object(server, 'api') as gateway:
            snapshot = Path(folder)/'antigravity.json'
            def publish(at, used):
                snapshot.write_text(json.dumps(dict(status='ok', measured_at=usage.stamp(at),
                    windows=[dict(group='Gemini Models', window='5h', used=used)])))
            def refresh():
                return self.post('antigravity', 'antigravity', {'X-Router-Read-Only': '1'})
            self.assertEqual(refresh()[0], 404)
            publish(NOW, 10)
            sock.is_socket.return_value = False
            self.assertFalse(self.overview()['antigravity']['usage_refresh']['supported'])
            sock.is_socket.return_value = True
            self.assertTrue(self.overview()['antigravity']['usage_refresh']['supported'])
            self.assertEqual(self.post('antigravity', 'other')[0], 404)
            self.assertEqual(self.post('antigravity', 'antigravity', {'Origin': 'https://invalid.test'})[0], 403)
            connect.assert_not_called()
            client = connect.return_value.__enter__.return_value
            def finish(_):
                self.assertEqual(refresh(), (409, {'error': 'busy'}))
                publish(NOW + 1, 20)
                return b''
            client.recv.side_effect = finish
            self.assertEqual(refresh(), (200, {'ok': True}))
            card = self.overview()['antigravity']
            self.assertEqual(card['windows'][0]['used'], 20)
            self.assertTrue(card['usage_refresh']['available_at'])
            self.assertEqual(refresh()[0], 429)
            client.connect.assert_called_once_with(str(sock))
            client.sendall.assert_not_called()
            gateway.assert_not_called()

    def test_antigravity_never_confirms_timeout_unchanged_or_failed_reading(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'CLAUDE_USAGE', Path(folder)/'claude.json'), \
                patch.object(server.socket, 'socket') as connect, patch.object(server, 'ANTIGRAVITY_MANUAL_DUE', 0):
            snapshot = Path(folder)/'antigravity.json'
            before = dict(status='ok', measured_at=usage.stamp(NOW),
                          windows=[dict(group='Gemini Models', window='weekly', used=50)])
            client = connect.return_value.__enter__.return_value
            def failed(_):
                snapshot.write_text(json.dumps(dict(before, status='error', error='cli_error')))
            for result in (TimeoutError('private detail'), lambda _: b'', failed):
                server.ANTIGRAVITY_MANUAL_DUE = 0
                snapshot.write_text(json.dumps(before))
                client.recv.side_effect = result
                self.assertEqual(self.post('antigravity', 'antigravity'), (503, {'error': 'usage_unavailable'}))
                self.assertEqual(self.overview()['antigravity']['usage_checked_at'], usage.stamp(NOW))

    def test_provider_error_still_returns_200_and_is_published(self):
        self.response = dict(status_code=503, body='private response')
        for provider in ('codex', 'claude', 'xai'):
            self.assertEqual(self.post(provider), (200, {'ok': True}))
            card = self.overview()[provider]
            self.assertEqual(card.get('quota_error') if provider == 'codex' else
                             card.get('status') if provider == 'claude' else card.get('usage_status'),
                             'Quota refresh unavailable' if provider == 'codex' else 'error')
            self.assertNotIn('private response', json.dumps(card))

    def test_failed_profile_can_retry_before_usage_provider_deadline(self):
        self.response = dict(status_code=429, header={'Retry-After': '7200'})
        self.assertEqual(self.post()[0], 200)
        self.elapsed = 60
        self.assertEqual(self.post(), (429, dict(error='rate_limited', retry_at=usage.stamp(NOW + 120))))
        info = self.overview()['claude']['usage_refresh']
        self.assertEqual(info['available_at'], usage.stamp(NOW + 120))
        self.assertEqual(info['usage_available_at'], usage.stamp(NOW + 7200))
        self.elapsed = 120
        self.post()
        self.assertEqual(len(self.profile_calls), 3)
        self.assertEqual(len(self.calls), 1)

    def test_floor_429_and_available_at_count_down_then_clear(self):
        self.assertEqual(self.post()[0], 200)
        self.elapsed = 59
        self.assertEqual(self.post(), (429, dict(error='rate_limited', retry_at=usage.stamp(NOW + 60))))
        self.elapsed = 60
        self.assertIsNone(self.overview()['claude']['usage_refresh']['available_at'])
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(len(self.calls), 2)

    def test_retry_after_429_wins_floor_and_local_hour_can_be_bypassed(self):
        self.response = dict(status_code=429, header={'Retry-After': '120'})
        self.assertEqual(self.post()[0], 200)
        self.elapsed = 60
        self.assertEqual(self.post(), (429, dict(error='rate_limited', retry_at=usage.stamp(NOW + 120))))
        self.assertEqual(self.overview()['claude']['usage_refresh']['usage_available_at'], usage.stamp(NOW + 120))
        self.elapsed = 120
        self.response = dict(status_code=200, body=claude_body())
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(len(self.calls), 2)

    def test_busy_unknown_and_unsupported(self):
        self.state.usage_cache.fetch(account(), lambda *a: self.response)
        self.state.usage_cache.entries[('claude', 'claude-a')]['inflight'] = True
        self.assertEqual(self.post(), (409, {'error': 'busy'}))
        self.assertEqual(self.post(key='missing.json'), (404, {'error': 'unknown_account'}))
        self.assertEqual(self.post('kimi'), (400, {'error': 'unsupported'}))
        self.assertEqual(self.calls, [])

    def test_codex_provider_retry_after_uses_the_shared_manual_budget(self):
        self.response = dict(status_code=429, header={'Retry-After': '120'})
        self.assertEqual(self.post('codex')[0], 200)
        self.elapsed = 60
        self.assertEqual(self.post('codex'), (429, dict(error='rate_limited', retry_at=usage.stamp(NOW + 120))))
        self.elapsed = 120
        self.response = dict(status_code=200)
        self.assertEqual(self.post('codex')[0], 200)
        self.assertEqual(self.post('codex')[0], 429)

    def test_csrf_host_body_checks_and_read_only_tailscale_transport(self):
        for headers, expected in (({'X-Router-Request': '0'}, 403),
            ({'Origin': 'https://evil.test'}, 403), ({'Sec-Fetch-Site': 'cross-site'}, 403),
            ({'Host': 'evil.test'}, 421), ({'Content-Type': 'text/plain'}, 400),
            ({'Content-Length': '2049'}, 400)):
            self.assertEqual(self.post(headers=headers)[0], expected)
        for data in ({}, {'provider': 'claude', 'key': 12}, {'provider': 'claude', 'key': ''},
                     {'provider': 'claude', 'key': 'a', 'extra': True}, []):
            self.assertEqual(self.post(data=data)[0], 400)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.post(headers={'X-Router-Read-Only': '1', 'X-Router-Transport': 'tailscale'}),
                         (200, {'ok': True}))

    def test_watch_owned_a_manual_gateway_read_wins_and_survives_scheduled_poll(self):
        watch = dict(id='claude', provider='claude', email=account()['email'], independent_windows=False,
            status='ok', checked_at=usage.stamp(NOW - 1), attempted_at=usage.stamp(NOW),
            windows=usage.normalize_claude(claude_body(100))['windows'])
        with patch.object(server, 'watch_accounts', return_value=[watch]), \
                patch.object(usage.time, 'time', side_effect=lambda: NOW + self.elapsed):
            self.state.data['claude_accounts'] = server.claude_routing_projection(self.rows, usage.stamp(NOW))
            self.assertEqual(self.post(), (200, {'ok': True}))
            card = self.overview()['claude']
            self.assertEqual((card['usage_source'], card['windows'][0]['used']), ('gateway', 15))
            polled = self.state.usage_cache.fetch(account(), Mock(side_effect=AssertionError('Watch owns polling')),
                runtime_rows=self.state.data['claude_accounts'], watched=[watch])
            self.assertEqual(polled['checked_at'], usage.stamp(NOW))
            self.assertEqual(len(self.calls), 1)
            self.elapsed = 1
            watch.update(checked_at=usage.stamp(NOW + 1))
            self.assertEqual(providers.groups(self.state.snapshot(), [watch])[1]['accounts'][0]['usage_source'], 'watch')

    def test_watch_retry_after_blocks_manual_read_and_is_exposed_in_overview(self):
        watch = dict(id='claude', provider='claude', email=account()['email'], independent_windows=False,
                     attempted_at=usage.stamp(NOW), provider_retry_at=usage.stamp(NOW + 7200))
        self.state.data['claude_accounts'] = server.claude_routing_projection(self.rows, usage.stamp(NOW))
        with patch.object(server, 'watch_accounts', return_value=[watch]):
            # The watch deadline holds usage only; the profile keeps its own 60 s manual floor.
            self.assertEqual(self.post(), (429, dict(error='rate_limited', retry_at=usage.stamp(NOW + 60))))
            self.assertEqual(len(self.profile_calls), 1)
            self.assertEqual(self.overview()['claude']['usage_refresh']['usage_available_at'], usage.stamp(NOW + 7200))
            self.assertIsNone(self.overview()['codex']['usage_refresh']['available_at'])
            self.assertIsNone(self.overview()['xai']['usage_refresh']['available_at'])
        self.assertEqual(self.calls, [])

    def test_codex_redemption_makes_exhausted_quota_due_now(self):
        self.state.refresh_usage('codex', account('codex')['name'])
        self.elapsed = 1
        with patch.object(server.routing_policy, 'reconcile', return_value=dict(status='disabled')):
            result = self.state.after_reset('codex-a')
        self.assertEqual(result['quota_refresh'], 'ok')
        self.assertEqual(len(self.calls), 2)
        self.state.codex_billing.refresh.assert_called_once()
        self.assertEqual(self.state.data['accounts'][0]['quota_checked_at'], usage.stamp(NOW + 1))

    def test_confirmed_codex_redemption_with_failed_gateway_recovery_is_still_due(self):
        self.state.refresh_usage('codex', account('codex')['name'])
        self.assertEqual(self.state.usage_cache.entries[('codex', 'codex-a')]['due'], 660)
        handler = object.__new__(server.Handler)
        handler.path = '/api/resets/consume'
        body = json.dumps(dict(account_id='codex-a', credit_id='one', confirmed=True)).encode()
        handler.headers = {'Host': 'router.localhost', 'X-Router-Request': '1',
                          'Content-Type': 'application/json', 'Content-Length': str(len(body))}
        handler.rfile, handler.connection, handler.send = io.BytesIO(body), Mock(), Mock()
        handler.server = SimpleNamespace(state=self.state)
        self.state.resets.consume.return_value = dict(outcome='reset', steps=dict(gateway_reset='failed'))
        handler.do_POST()
        self.assertEqual(handler.send.call_args.args[0], 200)
        self.assertEqual(self.state.usage_cache.entries[('codex', 'codex-a')]['due'], 0)

    def test_scheduled_poll_cannot_overwrite_manual_publication(self):
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                self.rows = [account(provider)]
                at_config, finish = threading.Event(), threading.Event()
                original = server.api
                def call(path, *args, **kwargs):
                    if path == '/config':
                        at_config.set()
                        if not finish.wait(5):
                            raise AssertionError('Poll was not released')
                        return {'routing': {}}
                    return original(path, *args, **kwargs)
                with patch.object(server, 'api', side_effect=call), \
                        patch.object(server, 'move_available', return_value=False), \
                        patch.object(server.routing_policy, 'reconcile'):
                    worker = threading.Thread(target=self.state._fetch)
                    worker.start()
                    try:
                        self.assertTrue(at_config.wait(5))
                        self.elapsed += 1
                        self.assertEqual(self.post(provider), (200, {'ok': True}))
                    finally:
                        finish.set()
                        worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(self.overview()[provider]['usage_checked_at'], usage.stamp(NOW + self.elapsed))

    def test_claude_redemption_only_schedules_next_poll_and_honours_retry_after(self):
        watch = dict(id='claude', provider='claude', email=account()['email'], independent_windows=False,
                     attempted_at=usage.stamp(NOW), next_attempt_at=usage.stamp(NOW + 3600))
        self.response = dict(status_code=200, body=claude_body(100, reset=NOW + 9000))
        with patch.object(server, 'watch_accounts', return_value=[watch]):
            self.state.refresh_usage('claude', account()['name'])
            self.elapsed = 1
            with patch.object(server, 'api', side_effect=AssertionError('Redemption must not wait for gateway')):
                self.state.after_claude_reset()
            self.assertEqual(len(self.calls), 1)
            self.state.usage_cache.fetch(account(), server.api, runtime_rows=self.rows, watched=[watch])
            self.assertEqual(len(self.calls), 2)
            self.response = dict(status_code=503, header={'Retry-After': '7200'})
            self.state.after_claude_reset()
            self.state.usage_cache.fetch(account(), server.api, runtime_rows=self.rows, watched=[watch])
            self.assertEqual(len(self.calls), 3)
            self.state.after_claude_reset()
            self.state.usage_cache.fetch(account(), server.api, runtime_rows=self.rows, watched=[watch])
            self.assertEqual(len(self.calls), 3)

    def test_watch_503_retry_after_survives_reload_and_blocks_only_matching_manual_account(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token, snapshot = root / 'token', root / 'claude-b.json'
            token.write_text('synthetic-token')
            with patch.dict(collector.os.environ, {'CLAUDE_B_EMAIL': account()['email']}), \
                    patch.object(collector, 'fetch_usage', side_effect=HTTPError(
                        'https://example.test', 503, '', {'Retry-After': '7200'}, None)), \
                    patch.object(collector, 'probe_usage', return_value=usage.normalize_claude(
                        claude_body(100, reset=NOW + 9000))['windows']):
                collector.collect_b(token, snapshot, NOW)
            watch = server.watch_account(snapshot, 'claude-b', 'Claude B', False, NOW)
            self.state.data['claude_accounts'] = server.claude_routing_projection(self.rows, usage.stamp(NOW))
            with patch.object(server, 'watch_accounts', return_value=[watch]):
                self.assertEqual(self.post(), (429, dict(error='rate_limited', retry_at=usage.stamp(NOW + 60))))
                self.assertEqual(len(self.profile_calls), 1)
                self.assertEqual(self.overview()['claude']['usage_refresh']['usage_available_at'], usage.stamp(NOW + 7200))
                self.assertIsNone(self.overview()['codex']['usage_refresh']['available_at'])
                self.assertIsNone(self.overview()['xai']['usage_refresh']['available_at'])
            self.assertEqual(self.calls, [])

    def test_claude_successful_reset_route_schedules_once(self):
        handler = object.__new__(server.Handler)
        handler.path = '/api/claude/resets/consume'
        body = json.dumps(dict(grant_id='one', confirmed=True)).encode()
        handler.headers = {'Host': 'router.localhost', 'X-Router-Request': '1',
                          'Content-Type': 'application/json', 'Content-Length': str(len(body))}
        handler.rfile, handler.connection, handler.send = io.BytesIO(body), Mock(), Mock()
        handler.server = SimpleNamespace(state=Mock())
        with patch.object(server, 'claude_request', return_value=dict(outcome='reset')):
            handler.do_POST()
        self.assertEqual(handler.send.call_args.args[0], 200)
        handler.server.state.after_claude_reset.assert_called_once_with()


class WatchSchedulingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.credentials = self.root / 'credentials.json'
        self.credentials.write_text(json.dumps(dict(claudeAiOauth=dict(
            accessToken='synthetic-token', expiresAt=(NOW + 90000) * 1000))))
        self.snapshot = self.root / 'claude.json'
        self.token = self.root / 'b-token'
        self.token.write_text('synthetic-token')

    def test_a_exhaustion_latest_reset_and_no_requests_before_due(self):
        for reset, weekly, expected in ((600, 900, 960), (600, 9000, 9060)):
            self.snapshot.unlink(missing_ok=True)
            with patch.object(collector, 'fetch_profile', return_value={}), patch.object(collector, 'fetch_usage',
                    return_value=claude_body(100, NOW + reset, 100, NOW + weekly)) as fetch:
                result = collector.collect(self.credentials, self.snapshot, NOW)
                self.assertEqual(result['next_attempt_at'], usage.stamp(NOW + expected))
                collector.collect(self.credentials, self.snapshot, NOW + expected - 1)
                fetch.assert_called_once()
                result = collector.collect(self.credentials, self.snapshot, NOW + expected)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(result['attempted_at'], usage.stamp(NOW + expected))

    def test_a_failed_reads_back_off_to_daily(self):
        self.credentials.write_text(json.dumps(dict(claudeAiOauth=dict(
            accessToken='synthetic-token', expiresAt=(NOW + 1000000) * 1000))))
        at = NOW
        with patch.object(collector, 'fetch_profile', return_value={}), patch.object(collector, 'fetch_usage',
                side_effect=URLError('synthetic')) as fetch:
            for attempt in range(11):
                result = collector.collect(self.credentials, self.snapshot, at)
                delay = min(86400, 300 * 2 ** attempt)
                self.assertEqual(result['next_attempt_at'], usage.stamp(at + delay))
                collector.collect(self.credentials, self.snapshot, at + delay - 1)
                self.assertEqual(fetch.call_count, attempt + 1)
                at += delay

    def test_a_retry_after_for_any_http_status_is_durable(self):
        for code in (429, 503, 403):
            self.snapshot.unlink(missing_ok=True)
            with patch.object(collector, 'fetch_profile', return_value={}), patch.object(collector, 'fetch_usage',
                    return_value=claude_body(100)):
                collector.collect(self.credentials, self.snapshot, NOW)
            with patch.object(collector, 'fetch_usage', side_effect=HTTPError(
                    'https://example.test', code, '', {'Retry-After': '7200'}, None)) as fetch:
                result = collector.collect(self.credentials, self.snapshot, NOW + 660)
                self.assertEqual(result['next_attempt_at'], usage.stamp(NOW + 7860))
                self.assertEqual(collector.previous_snapshot(self.snapshot)['provider_retry_at'], usage.stamp(NOW + 7860))
                collector.collect(self.credentials, self.snapshot, NOW + 4260)
                fetch.assert_called_once()

    def test_b_endpoint_exhaustion_defers_cli_and_endpoint_until_last_reset(self):
        with patch.object(collector, 'fetch_usage', return_value=claude_body(100, weekly_used=100)) as endpoint, \
                patch.object(collector, 'probe_usage', side_effect=AssertionError('Exhausted CLI must not run')):
            result = collector.collect_b(self.token, self.snapshot, NOW)
            for field in ('endpoint_next_attempt_at', 'cli_next_attempt_at'):
                self.assertEqual(result[field], usage.stamp(NOW + 3060))
            collector.collect_b(self.token, self.snapshot, NOW + 3059)
            endpoint.assert_called_once()
            collector.collect_b(self.token, self.snapshot, NOW + 3060)
            self.assertEqual(endpoint.call_count, 2)

    def test_b_cli_exhaustion_waits_for_reset_and_preserves_any_http_retry_after(self):
        windows = usage.normalize_claude(claude_body(100, NOW + 9000))['windows']
        for code in (429, 503, 403):
            self.snapshot.unlink(missing_ok=True)
            with patch.object(collector, 'fetch_usage', side_effect=HTTPError(
                    'https://example.test', code, '', {'Retry-After': '7200'}, None)) as endpoint, \
                    patch.object(collector, 'probe_usage', return_value=windows) as cli:
                result = collector.collect_b(self.token, self.snapshot, NOW)
                self.assertEqual(result['cli_next_attempt_at'], usage.stamp(NOW + 9060))
                self.assertEqual(result['endpoint_next_attempt_at'], usage.stamp(NOW + 9060))
                self.assertEqual(collector.b_snapshot(self.snapshot)['provider_retry_at'], usage.stamp(NOW + 7200))
                collector.collect_b(self.token, self.snapshot, NOW + 9059)
                cli.assert_called_once()
                endpoint.assert_called_once()
                collector.collect_b(self.token, self.snapshot, NOW + 9060)
                self.assertEqual(endpoint.call_count, 2)
                self.assertEqual(cli.call_count, 2)

    def test_aged_exhausted_watch_snapshots_are_fresh_until_scheduled_read_plus_grace(self):
        for independent in (False, True):
            self.snapshot.unlink(missing_ok=True)
            with patch.object(collector, 'fetch_usage', return_value=claude_body(100, NOW + 9000)), \
                    patch.object(collector, 'fetch_profile', return_value={}):
                result = (collector.collect_b(self.token, self.snapshot, NOW) if independent else
                          collector.collect(self.credentials, self.snapshot, NOW))
            deadline = 9360
            self.assertEqual(result['fresh_until'], usage.stamp(NOW + deadline))
            self.assertEqual(result['checked_at'], usage.stamp(NOW))
            for elapsed, status in ((1800, 'ok'), (2999, 'ok'), (3000, 'stale')):
                view = server.watch_account(self.snapshot, 'claude-b' if independent else 'claude',
                    'Claude', not independent, NOW + elapsed)
                self.assertEqual(view['status'], status)
                self.assertEqual(view['checked_at'], usage.stamp(NOW))
                self.assertEqual(view['fresh_until'], usage.stamp(NOW + deadline))

    def test_b_failed_fable_probe_with_exhausted_primary_avoids_haiku_request(self):
        windows = usage.normalize_claude(claude_body(100))['windows']
        with patch.object(collector, 'fetch_usage', side_effect=URLError('synthetic')), \
                patch.object(collector, 'probe_usage', side_effect=collector.UsageResponseError(
                    'cli_unavailable', windows=windows)) as cli:
            result = collector.collect_b(self.token, self.snapshot, NOW)
            cli.assert_called_once()
            self.assertEqual(result['cli_next_attempt_at'], usage.stamp(NOW + 660))


if __name__ == '__main__':
    unittest.main()
