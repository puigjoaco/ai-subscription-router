#!/usr/bin/env python3
"""One OpenAI overload must not stop every Codex conversation: check the shipped rule on an exact gateway binary.

OpenAI rejects a turn with `server_is_overloaded` inside an HTTP 200 stream and adds a retry hint
of about five minutes. The gateway honours that hint over `transient-error-cooldown-seconds`, so
without the rule one refusal takes that account's model out of routing for minutes and, with no
other usable account, every other Codex conversation gets an instant 503.

The installer's own ensure_codex_overload_rule() adds the rule to the running, isolated gateway, so
its in-place edit, hot reload and confirmation are exercised too. Synthetic credentials, a loopback
TLS mock and free ports only; it reuses the lab of gateway_upgrade_isolated.py.

    python3 tests/gateway_overload_isolated.py --binary /opt/cliproxyapi/<version>/cli-proxy-api [--accounts 2]

--without-rule shows the block and exits 1.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
import urllib.error
from unittest.mock import patch
import uuid

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway_upgrade_isolated as base

HINT = 325
OVERLOAD = {'type': 'error', 'sequence_number': 2, 'error': {
    'message': 'Our servers are currently overloaded. Please try again later.', 'type': 'service_unavailable_error',
    'param': None, 'code': 'server_is_overloaded', 'headers': {'retry-after': str(HINT), 'retry-after-ms': str(HINT * 1000)}}}


class OverloadHandler(base.Handler):
    """The upgrade mock, rejecting an `overload` account the way OpenAI does."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        account = self.headers.get('Authorization', '').removeprefix('Bearer ').removeprefix('synthetic-')
        with self.server.lock:
            self.server.records.append(account)
        shell = {'id': 'resp_isolated', 'object': 'response', 'model': body['model'], 'output': []}
        events = [{'type': kind, 'sequence_number': n, 'response': dict(shell, status='in_progress')}
                  for n, kind in enumerate(('response.created', 'response.in_progress'))]
        events.append(OVERLOAD if account in self.server.failures else {
            'type': 'response.completed', 'sequence_number': 2, 'response': dict(
                shell, status='completed', usage={'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5})})
        raw = ''.join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def ask(lab, session):
    """One streamed Codex request, as T3 sends it."""
    offset = len(lab.mock.records)
    request = base.urllib.request.Request(f'http://127.0.0.1:{lab.port}/v1/responses', data=json.dumps(
        {'model': 'gpt-6-luna', 'input': 'synthetic', 'instructions': 'synthetic', 'prompt_cache_key': session,
         'stream': True}).encode(), headers={'Authorization': 'Bearer ' + base.CLIENT_KEY,
                                             'Content-Type': 'application/json', 'session_id': session})
    try:
        with base.HTTP.open(request, timeout=60) as response:
            status, retry, text = response.status, response.headers.get('Retry-After'), response.read().decode()
    except urllib.error.HTTPError as error:
        status, retry, text = error.code, error.headers.get('Retry-After'), error.read().decode(errors='replace')
    return {'served': 'response.completed' in text, 'http': status, 'retry_after': retry,
            'accounts_tried': [name[-1] for name in lab.mock.records[offset:]]}


def install_rule(lab):
    """The deployment step itself, pointed at the lab's config file and management API."""
    spec = importlib.util.spec_from_file_location('install_operations', base.ROOT / 'scripts/install-operations.py')
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    inode, live = lab.config.stat().st_ino, str(uuid.uuid4())
    account = ask(lab, live)['accounts_tried']
    with patch.object(installer, 'GATEWAY_CONFIG', lab.config), \
            patch.object(installer, 'running_config', lambda: ({}, lab.management('/config'))):
        result = installer.ensure_codex_overload_rule()
        assert result.startswith('added') and lab.config.stat().st_ino == inode, result
        assert 'already has' in installer.ensure_codex_overload_rule()
    # The hot reload keeps live conversations on their account.
    assert [ask(lab, live)['accounts_tried'] for _ in range(2)] == [account] * 2
    return result


def scenario(lab, accounts):
    if accounts == 1:
        spare = next(r for r in lab.management('/auth-files')['files'] if r['email'].startswith('codex-B'))
        lab.management('/auth-files/status', {'name': spare['name'], 'disabled': True}, 'PATCH')
        time.sleep(1)
    pinned, other = str(uuid.uuid4()), str(uuid.uuid4())
    result = {'first': ask(lab, pinned)}
    lab.mock.failures['codex-' + result['first']['accounts_tried'][0]] = 'overload'
    result['overloaded'] = ask(lab, pinned)
    lab.mock.failures.clear()  # OpenAI has capacity again.
    result['same_conversation'], result['other_conversation'] = ask(lab, pinned), ask(lab, other)
    time.sleep(16)  # Past the configured 15-second transient cooldown.
    result['same_after_16_s'], result['other_after_16_s'] = ask(lab, pinned), ask(lab, other)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--accounts', type=int, choices=(1, 2), default=1)
    parser.add_argument('--without-rule', action='store_true')
    parser.add_argument('--scratch', type=Path, default=Path('~/.cache/agent-scratch/personal-codex-router').expanduser())
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    base.Handler = OverloadHandler
    with tempfile.TemporaryDirectory(prefix='gateway-overload-', dir=args.scratch) as directory:
        lab = base.Lab(Path(directory), args.binary.resolve())
        try:
            lab.start()
            config = yaml.safe_load(lab.config.read_text())
            config['routing']['cooldown']['transient-error-cooldown-seconds'] = 15
            lab.configure(config)
            installed = None if args.without_rule else install_rule(lab)
            result = scenario(lab, args.accounts)
        finally:
            lab.close()
    # The refused turn reports its error; every later one must be served, and a pinned conversation keeps its account.
    served = all(value['served'] for key, value in result.items() if key != 'overloaded')
    kept = result['first']['accounts_tried'] == result['same_conversation']['accounts_tried']
    print(json.dumps({'version': str(lab.version), 'accounts': args.accounts, 'installer': installed,
                      'served_after_recovery': served, 'kept_account': kept, **result}, indent=1))
    return 0 if served and kept else 1


if __name__ == '__main__':
    sys.exit(main())
