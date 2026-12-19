"""Informational quota notice, computed from the router's cached snapshot.

The notice reuses the routing policy's eligibility check. It never refreshes quota,
calls the gateway, or changes a model, account, spending permission or error
handling. It names no account. Shadow samples record what the notice would have said,
so it can be compared later with what each batch actually got.
"""
from bisect import bisect_right
import datetime as dt
import json
import math
import os
from pathlib import Path

import routing_policy
import usage_adapters

PROVIDERS = ('codex', 'claude')
SHADOW = Path('/var/lib/personal-codex-router/quota-notice')
SAMPLE_SECONDS = 60
RETENTION_DAYS = 14
# A provider's batch starts with its first request after IDLE_SECONDS without any.
# Its outcome is judged on the requests in the first OUTCOME_SECONDS, against the
# last sample taken at most SAMPLE_REACH seconds before that first request.
IDLE_SECONDS = 600
OUTCOME_SECONDS = 900
SAMPLE_REACH = 120
VERDICTS = {
    'included': {'served': 'agreed', 'mixed': 'agreed', 'limited': 'missed'},
    'credit_only': {'served': 'useful', 'mixed': 'useful', 'limited': 'missed'},
    'none': {'served': 'false_alarm', 'mixed': 'false_alarm', 'limited': 'useful'},
}


def age(value, now):
    moment = usage_adapters.epoch(value)
    return None if moment is None else round(now - moment)


def oldest_reading(overview, now, provider, emails):
    """The oldest quota reading behind the state, never a refreshed one."""
    gateway = overview.get('gateway', {})
    if provider == 'codex':
        values = [a.get('quota_checked_at') for a in gateway.get('accounts', []) if a.get('email') in emails]
    else:
        rows = gateway.get('claude_accounts', [])
        values = [usage_adapters.claude_observation(row, rows, overview.get('watch_accounts', []), now).get('checked_at')
                  for row in rows if row.get('email') in emails]
    moments = [m for m in map(usage_adapters.epoch, values) if m is not None]
    return usage_adapters.stamp(min(moments)) if moments else None


def provider_state(overview, now, provider):
    try:
        candidates, excluded = routing_policy.eligible_accounts(overview, now, provider, model_spent_ok=True)
    except routing_policy.ResetHold:
        return {'state': 'uncertain', 'reason': 'reset_pending'}
    except routing_policy.DataHold:
        return {'state': 'uncertain', 'reason': 'stale_or_missing'}
    except routing_policy.Hold:
        return {'state': 'uncertain', 'reason': 'unavailable'}
    except Exception:
        return {'state': 'uncertain', 'reason': 'unreadable'}
    if candidates:
        # Matches the router: included allowance is spent before paid credits.
        result = {'state': 'credit_only' if all(c.get('on_credits') for c in candidates.values()) else 'included'}
        emails = set(candidates)
    else:
        reasons = set(excluded.values())
        if reasons & {'no_data', 'disable_unconfirmed'}:
            # An account without a usable reading may still have allowance.
            return {'state': 'uncertain', 'reason': 'stale_or_missing'}
        emails = set(routing_policy.identities(provider, routing_policy.inventory_for(overview)))
        spent = reasons & {'no remaining allowance', 'quota_exhausted', 'rate_limited'}
        result = {'state': 'none', 'reason': 'no_accounts' if not emails else 'no_allowance' if spent else 'no_usable_account'}
    try:
        observed = oldest_reading(overview, now, provider, emails)
    except Exception:
        observed = None
    if observed is not None:
        result.update(observed_at=observed, age_seconds=age(observed, now))
    return result


def notice(overview, now, machine):
    """Two independent provider states; account identities never leave this function."""
    snapshot = usage_adapters.epoch(overview.get('gateway', {}).get('checked_at'))
    snapshot = None if snapshot is None else usage_adapters.stamp(snapshot)
    return {'mode': 'informational', 'machine': machine, 'generated_at': usage_adapters.stamp(now),
            'snapshot_at': snapshot, 'snapshot_age_seconds': age(snapshot, now),
            'providers': {provider: provider_state(overview, now, provider) for provider in PROVIDERS}}


class Shadow:
    """Silent, local samples of the notice; one JSON line a minute, kept for two weeks."""

    def __init__(self, directory=SHADOW):
        self.directory = Path(directory)
        self.last = None
        self.pruned = None

    def claim(self, now):
        """True once a minute; a failed sample also waits for the next minute."""
        if self.last is not None and 0 <= now - self.last < SAMPLE_SECONDS:
            return False
        self.last = now
        return True

    def record(self, summary, now, compute_ms):
        row = {'at': usage_adapters.stamp(now), 'compute_ms': round(compute_ms, 3),
               'states': {p: {k: v for k, v in summary['providers'][p].items() if k in ('state', 'reason', 'age_seconds')}
                          for p in PROVIDERS}}
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        day = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
        fd = os.open(self.directory / f'{day.isoformat()}.jsonl', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a') as stream:
            stream.write(json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')
        if self.pruned != day:
            self.pruned = day
            for path in self.directory.glob('*.jsonl'):
                try:
                    if (day - dt.date.fromisoformat(path.stem)).days > RETENTION_DAYS:
                        path.unlink()
                except ValueError:
                    pass

    def samples(self, since):
        rows = []
        for path in sorted(self.directory.glob('*.jsonl')):
            try:
                lines = path.read_text().splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    row = json.loads(line)
                    moment = usage_adapters.epoch(row['at'])
                    states = {p: row['states'][p]['state'] for p in PROVIDERS}
                except (ValueError, TypeError, KeyError):
                    continue
                if moment is not None and moment >= since:
                    rows.append({'at': moment, 'compute_ms': row.get('compute_ms'), 'states': states})
        return sorted(rows, key=lambda r: r['at'])


def batches(requests):
    """Group (time, failed, kind) requests into batches and judge each batch's start."""
    result = []
    for moment, failed, kind in sorted(requests, key=lambda r: r[0]):
        if not result or moment - result[-1]['last'] >= IDLE_SECONDS:
            result.append({'start': moment, 'last': moment, 'served': 0, 'limited': 0, 'failed': 0})
        batch = result[-1]
        batch['last'] = moment
        if moment - batch['start'] < OUTCOME_SECONDS:
            batch['served' if not failed else 'limited' if kind == 'rate_limit' else 'failed'] += 1
    for batch in result:
        batch['outcome'] = ('mixed' if batch['served'] and batch['limited'] else 'served' if batch['served']
                            else 'limited' if batch['limited'] else 'failed')
    return result


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1)] if ordered else None


def report(samples, requests, since, until):
    """Compare each batch's start with the notice sampled just before it. Counts only.

    Pass requests from IDLE_SECONDS before since, so a batch already running at since
    is not mistaken for one that starts there.
    """
    times = [s['compute_ms'] for s in samples if isinstance(s['compute_ms'], (int, float))]
    moments = [s['at'] for s in samples]
    result = {'mode': 'shadow', 'since': usage_adapters.stamp(since), 'until': usage_adapters.stamp(until),
              'samples': len(samples), 'idle_seconds': IDLE_SECONDS, 'outcome_seconds': OUTCOME_SECONDS,
              'compute_ms': {'p50': percentile(times, 0.5), 'p95': percentile(times, 0.95), 'max': max(times, default=None)},
              'providers': {}, 'totals': {}}
    for provider in PROVIDERS:
        rows = [r for r in requests.get(provider, []) if r[0] <= until]
        counts = {'batches': 0, 'verdicts': {}, 'states': {}}
        for batch in batches(rows):
            if not since <= batch['start'] <= until - OUTCOME_SECONDS:
                continue  # Started before the window, or still inside its outcome period.
            index = bisect_right(moments, batch['start']) - 1
            near = index >= 0 and batch['start'] - samples[index]['at'] <= SAMPLE_REACH
            state = samples[index]['states'][provider] if near else 'no_sample'
            if batch['outcome'] == 'failed':
                verdict = 'unrelated'
            elif state in VERDICTS:
                verdict = VERDICTS[state][batch['outcome']]
            else:
                verdict = 'uncertain' if state == 'uncertain' else 'no_sample'
            counts['batches'] += 1
            counts['verdicts'][verdict] = counts['verdicts'].get(verdict, 0) + 1
            outcomes = counts['states'].setdefault(state, {})
            outcomes[batch['outcome']] = outcomes.get(batch['outcome'], 0) + 1
            result['totals'][verdict] = result['totals'].get(verdict, 0) + 1
        result['providers'][provider] = counts
    return result
