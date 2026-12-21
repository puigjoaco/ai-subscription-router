"""Credential-free check that Claude models added by the overlay register and route unchanged.

Uses the upgrade mock; never contacts live management or inference. Pass the
upstream models.json and the overlay that watch-model-access.py built from it.
"""
import argparse
import json
from pathlib import Path
import tempfile
import urllib.error

import yaml

from gateway_upgrade_isolated import Lab, MANAGEMENT_KEY, wait_for

KEPT = ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-fable-5-2')


def models(lab):
    return {row['id'] for row in lab.request('/v1/models')['data']}


def refresh(lab):
    return lab.request('/v8/management/routing/model-definitions/refresh', {}, MANAGEMENT_KEY, 'POST')


def check_overlay(lab, upstream, overlay, added):
    baseline = models(lab)
    lab.check('embedded catalog omits the new models', not set(added) & baseline, added=added)
    try:
        lab.request('/v1/messages', {'model': added[0], 'max_tokens': 8,
                                     'messages': [{'role': 'user', 'content': 'OK'}]})
    except urllib.error.HTTPError as error:
        lab.check('missing registration reproduces HTTP 400', error.code == 400
                  and f'unknown provider for model {added[0]}' in error.read().decode())
    else:
        raise AssertionError('Unregistered model unexpectedly routed')

    selected = lab.root / 'catalog.json'
    selected.write_bytes(upstream.read_bytes())
    cfg = yaml.safe_load(lab.config.read_text())
    cfg['models'] = {'catalog': str(selected)}
    lab.request('/v8/management/config', cfg, MANAGEMENT_KEY, 'PATCH')
    # The config edit applies asynchronously; refresh until the gateway reads the file.
    wait_for(lambda: refresh(lab)['catalogs']['catalog'].get('source') == str(selected), timeout=60)
    lab.check('upstream catalog alone omits the new models', not set(added) & models(lab))
    # The watcher rewrites the same file and asks for a refresh; no config edit or restart.
    selected.write_bytes(overlay.read_bytes())
    result = refresh(lab)
    status = result['catalogs']['catalog']
    lab.check('overlay catalog refresh succeeds', result['ok'] and status['refreshed'] and not status.get('error')
              and status.get('source') == str(selected), result=result)
    wait_for(lambda: set(added) <= models(lab))
    lab.check('overlay refresh keeps every previous route', baseline <= models(lab))
    for model in (*added, *KEPT):
        attempts = lab.call('claude', model=model, extra={'max_tokens': 8, 'thinking': {'type': 'adaptive'}})
        lab.check(f'{model} upstream ID reaches mock unchanged',
                  len(attempts) == 1 and attempts[0]['body']['model'] == model,
                  thinking=attempts[0]['body'].get('thinking') if attempts else None)
    # Record what the gateway forwards for the thinking and effort settings that differ in 5.6.
    for model, extra in (('claude-sonnet-5-6', {'thinking': {'type': 'disabled'}}),
                         ('claude-opus-5-6', {'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'xhigh'}})):
        if model in added:
            attempts = lab.call('claude', model=model, extra={'max_tokens': 8, **extra})
            forwarded = attempts[0]['body'] if attempts else {}
            lab.check(f'{model} with {", ".join(sorted(extra))} reaches mock', len(attempts) == 1
                      and forwarded.get('model') == model, sent=extra,
                      forwarded={key: forwarded.get(key) for key in extra})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', type=Path, required=True)
    parser.add_argument('--overlay', type=Path, required=True)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--scratch', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    upstream, overlay = args.upstream.resolve(), args.overlay.resolve()
    before = {row['id'] for row in json.loads(upstream.read_text())['claude']}
    added = [row['id'] for row in json.loads(overlay.read_text())['claude'] if row['id'] not in before]
    assert added, 'The overlay adds no Claude model'
    args.scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.scratch, prefix='claude-overlay-') as directory:
        lab = Lab(Path(directory), args.binary.resolve())
        try:
            lab.start()
            check_overlay(lab, upstream, overlay, added)
        finally:
            lab.close()
            args.output.write_text(json.dumps(lab.evidence, indent=2) + '\n')


if __name__ == '__main__':
    main()
