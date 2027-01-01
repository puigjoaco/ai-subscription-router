"""Overlay of account-visible Codex models on the upstream gateway catalogs."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('watch_model_access', ROOT / 'scripts/watch-model-access.py')
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


def upstream_entry(slug, **extra):
    return dict(id=slug, object='model', owned_by='openai', type='openai', display_name=slug,
                version=slug, context_length=1, max_completion_tokens=128000,
                thinking={'levels': ['low']}, supportedInputModalities=['text'], **extra)


def account_entry(slug, plans=('plus', 'pro', 'team')):
    return dict(slug=slug, display_name=slug.upper(), description='New model', context_window=272000,
                visibility='list', available_in_plans=list(plans),
                supported_reasoning_levels=[{'effort': 'low'}, {'effort': 'max'}],
                input_modalities=['text', 'image', 'audio'])


def upstream(*slugs):
    return {channel: [upstream_entry(slug) for slug in slugs] for channel in watch.CODEX_CHANNELS} | {
        'claude': [upstream_entry('claude-x')]}


class OverlayTests(unittest.TestCase):
    def test_dashboard_bound_to_access_identity_not_just_filename_or_auth_index(self):
        import sys
        with patch.object(sys, 'path', [str(ROOT / 'dashboard'), *sys.path]):
            import account_access
            import codex_catalog
        row = dict(type='codex', name='a.json', email='a@example.test', auth_index='idx',
                   id_token={'chatgpt_account_id': 'a', 'plan_type': 'pro'})
        visible = dict(account_entry('model-A'), supported_reasoning_levels=[dict(effort='persistent')])
        models = [visible, dict(account_entry('model-B'), visibility='hidden')]
        response = dict(status_code=200, header={'ETag': 'tag'}, body={'models': models})
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, 'AUTH_DIR', Path(directory)), \
                patch.object(codex_catalog, 'ACCESS', Path(directory) / 'dashboard-access.json'), \
                patch.object(watch, 'management', side_effect=[{'files': [row]}, response]) as call:
            account, = watch.fetch_accounts({}, '1')
            watch.atomic_json(codex_catalog.ACCESS, watch.dashboard_access([account]))
            self.assertEqual(codex_catalog.ACCESS.stat().st_mode & 0o777, 0o640)
            projection = json.loads(codex_catalog.ACCESS.read_text())
            key = account_access.identity(row)
            self.assertEqual(projection, {key: dict(checked_at=account['checked_at'], current=True, plan_type='pro',
                                                    items=[dict(id='model-A', persistent=True)])})
            target = dict(access_identity=key)
            codex_catalog.attach_access([target], account['checked_at'] + 900)
            self.assertTrue(target['model_access']['current'])
            codex_catalog.attach_access([target], account['checked_at'] + 901)
            self.assertFalse(target['model_access']['current'])
            changed = dict(row, id_token={'chatgpt_account_id': 'b'})
            other = dict(access_identity=account_access.identity(changed))
            codex_catalog.attach_access([other])
            self.assertNotIn('model_access', other)
            call.side_effect = [{'files': [changed]}, {'status_code': 304}]
            stale, = watch.fetch_accounts({account['key']: account}, '1')
            self.assertNotIn('If-None-Match', call.call_args.args[1]['header'])
            self.assertEqual((stale['models'], stale['checked_at']), ([], None))
            self.assertFalse(watch.dashboard_access([stale])[other['access_identity']]['current'])
            downgraded = dict(row, id_token={'chatgpt_account_id': 'a', 'plan_type': 'free'})
            call.side_effect = [{'files': [downgraded]}, {'status_code': 304}]
            stale, = watch.fetch_accounts({account['key']: account}, '1')
            self.assertNotIn('If-None-Match', call.call_args.args[1]['header'])
            self.assertFalse(watch.dashboard_access([stale])[key]['current'])
            partial = dict(account, models=[visible, account_entry('invalid slug')])
            self.assertFalse(watch.dashboard_access([partial])[key]['current'])

    def test_a_network_outage_neither_counts_nor_notifies_but_a_refused_account_does(self):
        row = dict(type='codex', name='a.json', email='a@example.test', auth_index='a')
        offline = HTTPError('http://127.0.0.1:8317/v0/management/api-call', 502, 'Bad Gateway', {}, None)
        self.addCleanup(offline.close)
        refused = dict(status_code=401)
        as_user = Mock(return_value=SimpleNamespace(returncode=0))
        cache, seen = {}, []
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, 'AUTH_DIR', Path(directory)), \
                patch.object(watch, 'as_user', as_user), patch.object(watch, 'management') as call:
            for answer in [offline, TimeoutError()] * 2 + [refused] * 4:
                call.side_effect = [{'files': [row]}, answer]
                account, = watch.fetch_accounts(cache, '1')
                cache = {account['key']: account}
                seen.append((account['status'], account['failures'], as_user.call_count))
        self.assertEqual(seen, [('stale', 0, 0)] * 4 + [('stale', n, int(n >= 3)) for n in (1, 2, 3, 4)])
        # gdbus avoids the notify-send AppArmor denial inside the unit's mount namespace.
        command = as_user.call_args.args[0]
        self.assertEqual(command[0], '/usr/bin/gdbus')
        self.assertIn('"Codex model access check failed"', command)

    def test_disabled_lookup_only_for_unresolved_identity_bound_credit_reserve(self):
        row = dict(type='codex', name='a.json', email='a@example.test', auth_index='a',
                   id_token=dict(plan_type='pro', chatgpt_account_id='workspace'))
        peer = dict(row, name='b.json', email='b@example.test', auth_index='b')
        response = dict(status_code=200, body={'models': [account_entry('astra')]})
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, 'AUTH_DIR', Path(directory)), \
                patch.object(watch, 'CREDIT_CONTROLS', Path(directory)/'controls.json'), \
                patch.object(watch, 'management', side_effect=[{'files': [row]}, response]) as call:
            account, = watch.fetch_accounts({}, '1')
            marker = dict(access_identity=account['identity'])
            row['disabled'] = True
            for spend, pause, expected in (
                    (True, None, False), (False, marker, False), (True, dict(access_identity='old'), False),
                    (True, dict(marker, plan_type='pro', models=['astra']), True), (True, marker, True)):
                choice = dict(spend_credits=spend, paused=pause)
                watch.CREDIT_CONTROLS.write_text(json.dumps({'accounts': {row['email']: choice}}))
                call.side_effect = [{'files': [row, peer]}, response, response]
                accounts = watch.fetch_accounts({}, '1')
                self.assertEqual([a['pause_only'] for a in accounts], [True, False] if expected else [False])
                self.assertEqual(account['identity'] in watch.dashboard_access(accounts), expected)

    def test_merge_cases(self):
        cases = [
            # name, upstream slugs, client slugs, account slug, plans, channels, template, client added
            ('missing slug follows plans', ('gpt-6.2-astra', 'gpt-6.2-sol'), ('gpt-6.2-astra',), 'gpt-6.3-astra',
             ('plus', 'pro', 'business'), ['codex-team', 'codex-plus', 'codex-pro'], 'gpt-6.2-astra', True),
            ('newest sibling is the template', ('gpt-6.2-sol', 'gpt-6-astra', 'gpt-6.2-astra'), (), 'gpt-6.3-astra',
             ('pro',), ['codex-pro'], 'gpt-6.2-astra', True),
            ('no sibling uses the top model', ('gpt-6.2-sol', 'gpt-6-luna'), (), 'gpt-7-nova',
             ('free',), ['codex-free'], 'gpt-6.2-sol', True),
            ('unknown plans use every channel', ('gpt-6.2-astra',), (), 'gpt-6.3-astra',
             ('enterprise',), list(watch.CODEX_CHANNELS), 'gpt-6.2-astra', True),
            ('upstream already has it', ('gpt-6.3-astra', 'gpt-6.2-astra'), ('gpt-6.3-astra',), 'gpt-6.3-astra',
             ('pro',), [], None, False),
            ('only the client catalog lacks it', ('gpt-6.3-astra',), (), 'gpt-6.3-astra',
             ('pro',), [], None, True),
        ]
        for name, slugs, client_slugs, slug, plans, channels, template, client_added in cases:
            with self.subTest(name):
                models = upstream(*slugs)
                client = {'models': [{'slug': value, 'priority': 9} for value in client_slugs]}
                meta = account_entry(slug, plans)
                merged, merged_client, added = watch.overlay_catalogs(models, client, {slug: meta})
                self.assertEqual(models, upstream(*slugs), 'inputs stay untouched')
                self.assertEqual(merged['claude'], models['claude'])
                for channel in watch.CODEX_CHANNELS:
                    ids = [entry['id'] for entry in merged[channel]]
                    if channel not in channels:
                        self.assertEqual(merged[channel], models[channel])
                        continue
                    self.assertEqual(ids.count(slug), 1)
                    entry = merged[channel][ids.index(slug)]
                    self.assertEqual(ids[ids.index(slug) + 1], template)
                    self.assertEqual(entry, dict(upstream_entry(template), id=slug, display_name=slug.upper(),
                                                 description='New model', version=slug.rsplit('-', 1)[0],
                                                 context_length=272000, thinking={'levels': ['low', 'max']},
                                                 supportedInputModalities=['text', 'image', 'audio']))
                client_entries = [entry for entry in merged_client['models'] if entry['slug'] == slug]
                self.assertEqual(client_entries, [meta] if client_added else
                                 [{'slug': slug, 'priority': 9}])
                self.assertEqual(added, [slug] if channels or client_added else [])

    def test_anthropic_listed_claude_models_the_upstream_lacks_are_added(self):
        def caps(disabled=False, between=False):
            return {'effort': {'supported': True, 'low': {'supported': True}, 'max': {'supported': True},
                               'medium': {'supported': False}},
                    'thinking': {'supported': True, 'types': {'adaptive': {'supported': True},
                                                              'disabled': {'supported': disabled},
                                                              'between_tools': {'supported': between}}},
                    'image_input': {'supported': True}, 'server_tools': {'web_search': {'supported': False}}}
        claude = [dict(id='claude-opus-5', created=1, description='Old opus'),
                  dict(id='claude-opus-5-5', created=2, description='Opus', native_capabilities={'web_search': True},
                       thinking={'zero_allowed': False, 'dynamic_allowed': True, 'levels': ['high']}),
                  dict(id='claude-sonnet-5-5', created=2, description='Sonnet',
                       thinking={'zero_allowed': True, 'dynamic_allowed': True, 'disable_type': 'between_tools',
                                 'levels': ['high']})]
        models = upstream('gpt-6.2-astra') | {'claude': claude}
        listed = [dict(id='claude-sonnet-5-6', display_name='Claude Sonnet 5.6', created_at='2026-12-21T00:00:00Z',
                       max_input_tokens=500000, max_tokens=64000, capabilities=caps(), lifecycle='active'),
                  dict(id='claude-opus-5-6', display_name='Claude Opus 5.6', created_at='2026-12-21T00:00:00Z',
                       capabilities=caps(between=True)),
                  dict(id='claude-opus-5-5', display_name='Renamed', capabilities=caps(disabled=True)),
                  dict(id='claude-opus-4-9', lifecycle='deprecated'),
                  dict(id='claude-ember-1', display_name='No sibling'),
                  dict(id='claude-3-9-sonnet-20270101')]
        snapshot = json.loads(json.dumps(models))
        merged, _, added = watch.overlay_catalogs(models, {'models': [{'slug': 'x'}]}, {}, listed)
        self.assertEqual(models, snapshot, 'inputs stay untouched')
        self.assertEqual(added, ['claude-opus-5-6', 'claude-sonnet-5-6'])
        ids = [entry['id'] for entry in merged['claude']]
        self.assertEqual(ids, ['claude-opus-5', 'claude-opus-5-6', 'claude-opus-5-5', 'claude-sonnet-5-6',
                               'claude-sonnet-5-5'])
        sonnet, opus = merged['claude'][3], merged['claude'][1]
        self.assertEqual(sonnet, {'id': 'claude-sonnet-5-6', 'display_name': 'Claude Sonnet 5.6', 'created': 1797811200,
                                  'description': 'Sonnet', 'context_length': 500000, 'max_completion_tokens': 64000,
                                  'thinking': {'zero_allowed': False, 'dynamic_allowed': True, 'levels': ['low', 'max']},
                                  'supportedInputModalities': ['text', 'image']})
        self.assertEqual(opus['thinking'], {'zero_allowed': True, 'dynamic_allowed': True,
                                            'disable_type': 'between_tools', 'levels': ['low', 'max']})
        self.assertNotIn('native_capabilities', opus)
        self.assertEqual(merged['claude'][2], claude[1], 'upstream entries always win')

    def test_claude_list_comes_from_an_enabled_account_or_the_last_good_copy(self):
        files = {'files': [dict(type='claude', auth_index='off', disabled=True), dict(type='codex', auth_index='c'),
                           dict(type='claude', auth_index='a'), dict(type='claude', auth_index='b')]}
        good = {'status_code': 200, 'body': json.dumps({'data': [{'id': 'claude-opus-5-6'}]})}
        cases = [('first account answers', [files, good], [{'id': 'claude-opus-5-6'}], ['a']),
                 ('falls through to the next account', [files, OSError(), good], [{'id': 'claude-opus-5-6'}],
                  ['a', 'b']),
                 ('keeps the last good list', [files, {'status_code': 401, 'body': {}}, {'status_code': 200,
                                                                                         'body': {'data': []}}],
                  [{'id': 'previous'}], ['a', 'b'])]
        for name, responses, expected, asked in cases:
            with self.subTest(name), patch.object(watch, 'management', side_effect=responses) as call:
                self.assertEqual(watch.fetch_claude_models([{'id': 'previous'}]), expected)
                calls = [c.args[1] for c in call.call_args_list[1:]]
                self.assertEqual([c['auth_index'] for c in calls], asked)
                self.assertEqual(calls[0]['url'], watch.CLAUDE_MODELS)
                self.assertEqual(calls[0]['header']['Authorization'], 'Bearer $TOKEN$')

    def test_saved_claude_list_keeps_new_models_when_no_account_answers(self):
        saved = [dict(id='claude-opus-5-6', display_name='Claude Opus 5.6')]
        models = upstream('gpt-6.2-astra') | {'claude': [dict(id='claude-opus-5-5', created=2)]}
        fetched = {'models.json': models, 'codex_client_models.json': {'models': [{'slug': 'gpt-6.2-astra'}]}}
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, 'CATALOG', Path(directory)), \
                patch.object(watch, 'fetch_upstream', side_effect=lambda name, etags: (fetched[name], {})), \
                patch.object(watch, 'management', side_effect=OSError()), \
                patch.object(watch, 'refresh_router_catalogs') as refresh:
            overlay, refreshed = watch.refresh_overlay({}, {'claude_models': saved})
            written = json.loads((Path(directory) / 'models.json').read_text())
        self.assertEqual((overlay['claude_models'], overlay['catalog_overlay'], refreshed), (saved, ['claude-opus-5-6'], True))
        self.assertEqual([entry['id'] for entry in written['claude']], ['claude-opus-5-6', 'claude-opus-5-5'])
        refresh.assert_called_once()

    def test_a_catalog_with_a_repeated_model_is_not_taken_from_upstream(self):
        models = upstream('gpt-6.2-astra')
        self.assertTrue(watch.valid_upstream('models.json', models | {'notes': ['a', 'a'], 'updated': 'today'}))
        for channel in ('claude', 'codex-pro', 'vertex'):
            repeated = models | {channel: [upstream_entry('same'), upstream_entry('other'), upstream_entry(' same ')]}
            self.assertFalse(watch.valid_upstream('models.json', repeated), channel)
        broken = json.dumps(models | {'claude': [upstream_entry('same')] * 2}).encode()
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, 'STATE', Path(directory)), \
                patch.object(watch, 'urlopen') as opened, redirect_stdout(io.StringIO()):
            (Path(directory) / 'upstream-models.json').write_text(json.dumps(models))
            opened.return_value.__enter__.return_value = Mock(read=Mock(return_value=broken), headers={})
            self.assertEqual(watch.fetch_upstream('models.json', {}), (models, {}))
            self.assertEqual(opened.call_count, len(watch.UPSTREAM['models.json']))

    def test_a_refused_catalog_leaves_the_accepted_one_on_disk(self):
        names = ('models.json', 'codex_client_models.json')
        fetched = {names[0]: upstream('gpt-6.2-astra'), names[1]: {'models': [{'slug': 'gpt-6.2-astra'}]}}
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, 'CATALOG', Path(directory)), \
                patch.object(watch, 'fetch_upstream', side_effect=lambda name, etags: (fetched[name], {})), \
                patch.object(watch, 'fetch_claude_models', return_value=[]), patch.object(watch, 'management') as management:
            paths = [Path(directory) / name for name in names]
            read = lambda: ['gpt-6.3-astra' if '6.3' in path.read_text() else 'gpt-6.2-astra' for path in paths]
            good = [{'source': str(path), 'refreshed': True} for path in paths]
            bad = [{'source': str(path), 'refreshed': False, 'error': 'no valid model catalog source'} for path in paths]
            answer = lambda catalog, codex: {'catalogs': {'catalog': catalog, 'codex-catalog': codex}}
            management.return_value = answer(*good)
            accepted = watch.refresh_overlay({}, {})[0]
            earlier = [path.read_text() for path in paths]
            fetched.update({names[0]: upstream('gpt-6.3-astra'), names[1]: {'models': [{'slug': 'gpt-6.3-astra'}]}})
            elsewhere = {'source': watch.UPSTREAM[names[0]][0], 'refreshed': True}
            for name, reply, kept in (
                    ('both refused', answer(*bad), ['gpt-6.2-astra', 'gpt-6.2-astra']),
                    ('only the client catalog refused', answer(good[0], bad[1]), ['gpt-6.3-astra', 'gpt-6.2-astra']),
                    ('the gateway reads another source', answer(elsewhere, elsewhere), ['gpt-6.3-astra', 'gpt-6.3-astra']),
                    ('an error without catalogs', {'error': 'busy'}, ['gpt-6.2-astra', 'gpt-6.2-astra']),
                    ('no answer', OSError(), ['gpt-6.2-astra', 'gpt-6.2-astra'])):
                for path, content in zip(paths, earlier):
                    path.write_text(content)
                management.side_effect, management.return_value = (reply, None) if isinstance(reply, OSError) else (None, reply)
                with self.subTest(name), self.assertRaises((watch.WatchError, OSError)):
                    watch.refresh_overlay({}, accepted)
                self.assertEqual(read(), kept, name)
            write, writes = watch.atomic_json, []

            def full_disk(path, data):
                writes.append(path.name)
                if len(writes) == 2:
                    raise OSError()
                write(path, data)

            with patch.object(watch, 'atomic_json', side_effect=full_disk), self.assertRaises(OSError):
                watch.refresh_overlay({}, accepted)
            self.assertEqual((read(), len(writes)), (['gpt-6.2-astra', 'gpt-6.2-astra'], 4))
            management.side_effect, management.return_value = None, answer(*good)
            self.assertTrue(watch.refresh_overlay({}, accepted)[1])  # The next run asks for the new one again.
            self.assertEqual(read(), ['gpt-6.3-astra', 'gpt-6.3-astra'])

    def test_gateway_rejection_or_wrong_source_is_a_failure(self):
        good = {'source': str(watch.CATALOG / 'models.json'), 'refreshed': True}
        codex = {'source': str(watch.CATALOG / 'codex_client_models.json'), 'refreshed': True}
        cases = [
            ('accepted, unrelated devin error', {'catalog': good, 'codex-catalog': codex,
                                                 'devin-catalog': {'error': 'offline'}}, None),
            ('rejected codex catalog', {'catalog': good, 'codex-catalog': dict(codex, error='bad')}, ValueError),
            ('config still uses upstream', {'catalog': dict(good, source=watch.UPSTREAM['models.json'][0]),
                                            'codex-catalog': codex}, ValueError),
        ]
        for name, catalogs, error in cases:
            with self.subTest(name), patch.object(watch, 'management', return_value={'catalogs': catalogs}):
                if error:
                    with self.assertRaises(error):
                        watch.refresh_router_catalogs()
                else:
                    watch.refresh_router_catalogs()

    def test_access_version_uses_newest_stable_release(self):
        cases = [('0.177.1', '0.178.0', '0.178.0'), ('0.177.1', '0.179.0-alpha.1', '0.177.1'),
                 ('0.177.1', '0.170.0', '0.177.1'), ('0.177.1', OSError(), '0.177.1')]
        for installed, latest, expected in cases:
            with self.subTest(latest=latest):
                result = latest if isinstance(latest, Exception) else None
                with patch.object(watch, 'request_json', side_effect=result,
                                  return_value={'version': latest}):
                    version, cache = watch.access_client_version(installed, {})
                self.assertEqual(version, expected)
                self.assertEqual(watch.access_client_version(installed, cache)[0], expected)
                # A later failed check keeps the last good release.
                with patch.object(watch, 'request_json', side_effect=OSError()):
                    kept, _ = watch.access_client_version(
                        installed, {'version': '0.178.0', 'checked_at': 0})
                self.assertEqual(kept, '0.178.0')


class PortableUpdateTests(unittest.TestCase):
    def test_desktop_user_comes_from_site_config(self):
        user = SimpleNamespace(pw_name='friend', pw_uid=1001, pw_gid=1002, pw_dir='/home/friend')
        with tempfile.TemporaryDirectory() as state, \
                patch.object(watch.site_config, 'desktop', return_value=user), \
                patch.object(watch, 'STATE', Path(state)), \
                patch.object(watch, 'update') as update:
            watch.main()
        update.assert_called_once_with()
        self.assertEqual((watch.USER, watch.USER_UID, watch.USER_GID), ('friend', 1001, 1002))
        for path in (watch.CONFIG, watch.SOCKET, watch.CODEX_PACKAGE, watch.USER_CATALOG,
                     watch.USER_CATALOG_UNIT, watch.GATEWAY_ENV_FILE):
            self.assertTrue(path.is_relative_to('/home/friend'), path)
        self.assertEqual(watch.GATEWAY_ENV_OWNER, 1001)

    def test_desktop_only_steps_run_only_when_their_files_exist(self):
        # name, client provider (None: no file), standalone package, user catalog unit
        cases = [('plain install', None, False, False),
                 ('client on another provider', 'openai', True, True),
                 ('gateway client without user catalog', 'personal_codex_gateway', True, False),
                 ('desktop with everything', 'personal_codex_gateway', True, True)]
        for name, provider, package, unit in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                home, state = Path(directory) / 'home', Path(directory) / 'state'
                state.mkdir()
                watch.configure(SimpleNamespace(pw_name='friend', pw_uid=1001, pw_gid=1001, pw_dir=str(home)))
                if provider:
                    watch.CONFIG.parent.mkdir(parents=True)
                    watch.CONFIG.write_text(f'model_provider = "{provider}"\n')
                if package:
                    watch.CODEX_PACKAGE.parent.mkdir(parents=True)
                    watch.CODEX_PACKAGE.write_text('{"version": "0.170.0"}')
                if unit:
                    watch.USER_CATALOG_UNIT.parent.mkdir(parents=True)
                    watch.USER_CATALOG_UNIT.write_text('[Service]\n')
                    watch.USER_CATALOG.parent.mkdir(parents=True)
                    watch.USER_CATALOG.write_text(json.dumps({'models': [account_entry('gpt-6.3-astra')]}))
                account = {'key': 'a', 'label': 'A', 'models': [account_entry('gpt-6.3-astra')]}
                as_user = Mock(return_value=SimpleNamespace(returncode=0))
                router = Mock(return_value=[{'slug': 'gpt-6.3-astra'}])

                async def snapshot():
                    return {'running': False, 'idle': False, 'models': set()}
                daemon = Mock(side_effect=snapshot)
                with patch.object(watch, 'STATE', state), patch.object(watch, 'CATALOG', state), \
                        patch.object(watch, 'request_json', return_value={'version': '0.178.0'}), \
                        patch.object(watch, 'fetch_accounts', return_value=[
                            account, dict(account, pause_only=True, key='b', models=[account_entry('paused-only')])
                        ]) as fetch, \
                        patch.object(watch, 'refresh_overlay', return_value=(
                            {'catalog_overlay': ['gpt-6.3-astra']}, True)), \
                        patch.object(watch, 'router_models', router), \
                        patch.object(watch, 'as_user', as_user), \
                        patch.object(watch, 'daemon_snapshot', daemon), \
                        patch.object(watch.time, 'sleep'), redirect_stdout(io.StringIO()):
                    watch.update()
                client = provider == 'personal_codex_gateway'
                self.assertEqual(fetch.call_args.args[1], '0.178.0')
                self.assertEqual(json.loads((state/'state.json').read_text())['known_models'], ['gpt-6.3-astra'])
                self.assertEqual(router.called, client)
                started = [call for call in as_user.call_args_list if 'start' in call.args[0]]
                self.assertEqual(bool(started), client and unit)
                self.assertEqual(daemon.called, client and unit)
                status = json.loads((state / 'status.json').read_text())
                self.assertEqual((status['router_pending'], status['catalog_overlay'], status['reload_pending']),
                                 ([], ['gpt-6.3-astra'], client and unit))

    def test_overlay_failure_keeps_the_saved_claude_list(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            watch.configure(SimpleNamespace(pw_name='friend', pw_uid=1001, pw_gid=1001, pw_dir=str(state / 'home')))
            saved = [{'id': 'claude-opus-5-6'}]
            (state / 'state.json').write_text(json.dumps({'claude_models': saved, 'catalog_overlay': ['claude-opus-5-6'],
                                                          'overlay_hash': 'old', 'upstream_etags': {'url': 'tag'}}))
            account = {'key': 'a', 'label': 'A', 'models': [account_entry('gpt-6.3-astra')]}
            with patch.object(watch, 'STATE', state), patch.object(watch, 'CATALOG', state), \
                    patch.object(watch, 'request_json', return_value={'version': '0.178.0'}), \
                    patch.object(watch, 'fetch_accounts', return_value=[account]), \
                    patch.object(watch, 'refresh_overlay', side_effect=ValueError('rejected')), \
                    self.assertRaises(ValueError):
                watch.update()
            kept = json.loads((state / 'state.json').read_text())
        self.assertEqual((kept['claude_models'], kept['catalog_overlay']), (saved, ['claude-opus-5-6']))
        self.assertFalse({'overlay_hash', 'upstream_etags'} & set(kept))  # Ask upstream and the gateway again.

    def test_failure_line_names_the_watcher_check_but_not_other_error_text(self):
        line = watch.failure_line(watch.WatchError('Gateway did not accept the catalog overlay'))
        self.assertEqual(line, 'Model access refresh failed (WatchError: Gateway did not accept the catalog overlay); '
                               'preserving working state')
        self.assertEqual(watch.failure_line(ValueError("invalid literal for int(): 'response data'")),
                         'Model access refresh failed (ValueError); preserving working state')

    def test_no_known_client_version_is_a_failure(self):
        with patch.object(watch, 'request_json', side_effect=OSError()), self.assertRaises(ValueError):
            watch.access_client_version(None, {})


if __name__ == '__main__':
    unittest.main()
