#!/usr/bin/env python3
"""Print the allowance left and its reset for each signed-in account, without emails or keys.

    router-quota          one line per limit
    router-quota --json   the same rows for scripts

Reads this computer's dashboard and changes nothing. Accounts are numbered in the order of
their dashboard cards. An account at 0% that says "on credits" still serves requests, unless it
is also cooling down.
"""
import argparse
import datetime as dt
import json
import sys
import time
from urllib.request import Request, urlopen

URL = 'http://127.0.0.1:8320/api/overview?since='
STATUS = {'ready': 'ready', 'on_credits': 'on credits', 'quota_exhausted': 'out', 'rate_limited': 'rate limited',
          'provider_unavailable': 'unavailable', 'auth_required': 'sign in required', 'disabled': 'off',
          'disable_unconfirmed': 'off'}


def epoch(value):
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() if isinstance(value, str) else value


def local(moment):
    return None if moment is None else dt.datetime.fromtimestamp(moment).astimezone().isoformat(timespec='seconds')


def credits_usable(account):
    credits = account.get('usage_credits') or {}
    return bool((account.get('credit_spending') or {}).get('enabled') and not credits.get('limit_reached')
                and (credits.get('unlimited') or (credits.get('balance') or 0) > 0))


def status(account, health):
    if account.get('watch_only'):
        return None  # Its app connects directly, so the router only knows the readings.
    availability = account.get('availability') or {}
    state, model_only = availability.get('state'), availability.get('scope') == 'model'
    # The gateway learns about a Claude sign-out or an empty limit late; the dashboard's health already knows.
    if health == 'sign_in_required':
        return 'sign in required'
    if state == 'paused':  # Held while another account still has included allowance.
        return 'credits on standby' if account['credit_spending']['enabled'] else 'out'
    if account.get('disabled') or account.get('routing_enabled') is False or account.get('routing_draining'):
        return 'off'
    if health == 'limited' or state == 'quota_exhausted':
        # Any cooldown, even one model's, replaces "on credits" with "exhausted" in the state.
        return 'on credits, cooling down' if credits_usable(account) else 'out'
    if model_only and health != 'stale' and not account.get('quota_error'):
        return 'ready, some models cooling down'
    return STATUS.get(state, 'unknown') + (' on some models' if model_only else '')


def rows(overview, now):
    result = []
    health = {(a['provider'], a['key']): a['status'] for a in overview['health']['accounts']}
    for group in overview['providers']:
        order = overview['layout']['accounts'][group['id']]
        for number, account in enumerate(sorted(group['accounts'], key=lambda a: order.index(a['key'])), 1):
            if account.get('error') == 'not_signed_in':
                continue
            row = dict(account=f'{group["name"]} {number}', plan=account.get('plan'), limit=None, left_percent=None,
                       resets_at=None, read_at=None, status=status(account, health.get((group['id'], account['key']))), credits=None)
            if 'credits' in (row['status'] or ''):
                row['credits'] = (account.get('usage_credits') or {}).get('balance')
            for window in account.get('windows') or [{}]:
                reset = window.get('resets_at')
                # A reading from before its reset says nothing about the new period.
                current = reset is None or reset > now
                result.append(dict(row, limit=window.get('label'), left_percent=window.get('remaining') if current else None,
                                   resets_at=local(reset), read_at=local(epoch(window.get('measured_at')))))
    return result


def span(seconds):
    minutes = max(0, int(seconds // 60))
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    return f'{days}d {hours}h' if days else f'{hours}h {minutes}m' if hours else f'{minutes}m'


def table(items, now):
    lines = [('ACCOUNT', 'PLAN', 'LIMIT', 'LEFT', 'RESETS', 'READ', 'STATUS')]
    for item in items:
        left, reset, read = item['left_percent'], epoch(item['resets_at']), epoch(item['read_at'])
        lines.append((
            item['account'], item['plan'] or '-', item['limit'] or '-', '?' if left is None else f'{round(left, 1):g}%',
            '-' if reset is None else 'due, waiting for a new reading' if reset <= now else
            f'{dt.datetime.fromtimestamp(reset):%Y-%m-%d %H:%M} (in {span(reset - now)})',
            '-' if read is None else span(now - read) + ' ago',
            (item['status'] or '-') + (f' ({item["credits"]:,.0f} left)' if item['credits'] is not None else '')))
    widths = [max(map(len, column)) for column in zip(*lines)]
    return '\n'.join('  '.join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--json', action='store_true', help='print the rows as JSON')
    args = parser.parse_args()
    now = time.time()
    # A whole recent hour is the cheapest usage range the dashboard can answer.
    since = f'{dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y-%m-%dT%H:00:00Z}'
    try:
        with urlopen(Request(URL + since, headers={'X-Router-Request': '1'}), timeout=15) as response:
            overview = json.load(response)
    except (OSError, ValueError) as error:
        raise SystemExit(f'The dashboard on 127.0.0.1:8320 did not answer ({type(error).__name__}).')
    if overview['gateway'].get('online') is not True:
        print('The gateway is offline: these are the last known readings.', file=sys.stderr)
    items = rows(overview, now)
    print(json.dumps(items, indent=2) if args.json else table(items, now))


if __name__ == '__main__':
    main()
