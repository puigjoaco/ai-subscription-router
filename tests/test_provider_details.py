"""Provider-reported account details; no credentials or real accounts."""
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import subscriptions
import usage_adapters as usage

NOW = 1800000000


def account():
    return dict(type='claude', name='claude-fixture.json', auth_index='claude-fixture',
                email='owner@example.test', status='active', disabled=False)


class AccountDetailsTests(unittest.TestCase):
    def test_claude_extra_usage_unknown_is_not_off_and_reason_is_allowlisted(self):
        body = dict(seven_day=dict(utilization=0, resets_at=usage.stamp(NOW+604800)))
        for value in (None, {}, {'is_enabled': 'false'}):
            body['extra_usage'] = value
            self.assertIsNone(usage.normalize_claude(body)['extra_usage'])
        body['extra_usage'] = dict(is_enabled=False, disabled_reason='out_of_credits',
                                  used_credits=0, currency='USD')
        extra = usage.normalize_claude(body)['extra_usage']
        self.assertFalse(extra['enabled'])
        self.assertEqual((extra['used'], extra['disabled_reason']), (0, 'out_of_credits'))
        body['extra_usage']['disabled_reason'] = 'private-message'
        self.assertNotIn('private-message', json.dumps(usage.normalize_claude(body)))

    def test_claude_multiplier_only_uses_a_known_provider_tier(self):
        raw = dict(account=dict(email='owner@example.test', has_claude_max=True),
                   organization=dict(subscription_status='active'))
        for tier, expected in (('default_claude_max_20x', 20), ('default_claude_max_5x', 5),
                               ('unknown_20x', None)):
            body = copy.deepcopy(raw)
            body['organization']['rate_limit_tier'] = tier
            self.assertEqual(subscriptions.normalize(body, account())['usage_multiplier'], expected)


if __name__ == '__main__':
    unittest.main()
