"""Pure decisions of the automatic gateway upgrader."""
import datetime as dt
from contextlib import ExitStack, redirect_stdout
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('upgrade_gateway', ROOT / 'scripts/upgrade-gateway.py')
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)

ARGS = ' -config /etc/cliproxyapi/config.yaml'


def selector(version, comment='# note\n'):
    return f'[Service]\n{comment}ExecStart=\nExecStart=/opt/cliproxyapi/{version}/cli-proxy-api{ARGS}\n'


LIVE = {'model-catalog-updates.conf': selector('7.3.11', ''),
        'zz-config-write.conf': '[Service]\nReadWritePaths=/etc/cliproxyapi/config.yaml\n',
        'zz-gateway-8.0.43.conf.staged': selector('8.0.43'),
        'zz-gateway-8.0.47.conf.rollback-8.0.79': selector('8.0.47'),
        'zz-gateway-8.0.79.conf.rollback-8.1.12': selector('8.0.79'),
        'zz-gateway-8.1.12.conf': selector('8.1.12')}


def release(tag, hours_old, draft=False, prerelease=False, now=1_800_000_000):
    published = dt.datetime.fromtimestamp(now - hours_old * 3600, dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    return dict(tag_name=tag, draft=draft, prerelease=prerelease, published_at=published)


class UpgradeDecisionTests(unittest.TestCase):
    def test_version_keys(self):
        for value, expected in (('8.1.21', (8, 1, 21)), ('v8.1.9', (8, 1, 9)), ('8.1.21-rc1', None),
                                ('dev', None), (None, None)):
            with self.subTest(value):
                self.assertEqual(upgrade.vkey(value), expected)
        self.assertLess(upgrade.vkey('8.1.9'), upgrade.vkey('8.1.10'))

    def test_choose_release(self):
        now = 1_800_000_000
        rows = [release('v8.2.0', 2, draft=True), release('v8.1.22', 2, prerelease=True), release('v8.1.21', 6),
                release('v8.1.20', 40), release('v8.1.19', 60), release('v8.1.12', 200), release('nightly', 1)]
        for case, kwargs, expected in (
                ('newest old enough', dict(min_age=24 * 3600), '8.1.20'),
                ('no soak', dict(min_age=0), '8.1.21'),
                ('rejected skipped', dict(min_age=0, rejected=['8.1.21']), '8.1.20'),
                ('pinned', dict(min_age=0, pinned='8.1.19'), '8.1.19'),
                ('pinned but too young', dict(min_age=24 * 3600, pinned='8.1.21'), None),
                ('nothing newer', dict(min_age=0, current='8.1.21'), None)):
            with self.subTest(case):
                current = kwargs.pop('current', '8.1.12')
                self.assertEqual(upgrade.choose_release(rows, current, now, **kwargs)[0], expected)

    def test_selector_parsing(self):
        for text, expected in ((selector('8.1.12'), ('8.1.12', ARGS)),
                               (selector('8.1.12', '; other\n'), ('8.1.12', ARGS)),
                               (LIVE['zz-config-write.conf'], None),
                               (selector('8.1.12') + 'Environment=X=1\n', None),
                               ('[Service]\nExecStart=/opt/cliproxyapi/8.1.12/cli-proxy-api\n', None)):
            with self.subTest(text):
                self.assertEqual(upgrade.selector(text), expected)
        self.assertEqual(upgrade.active_selector(LIVE), 'zz-gateway-8.1.12.conf')
        self.assertEqual(upgrade.current_version(LIVE), '8.1.12')
        self.assertEqual(upgrade.selector(upgrade.staged_text('8.1.21', ARGS, '2026-12-11')), ('8.1.21', ARGS))

    def test_switch_and_rollback_round_trip(self):
        staged = LIVE | {'zz-gateway-8.1.21.conf.staged': selector('8.1.21')}
        plan = upgrade.switch_plan(staged, '8.1.12', '8.1.21')
        switched = upgrade.apply_plan(staged, plan)
        self.assertEqual(upgrade.current_version(switched), '8.1.21')
        self.assertIn('zz-gateway-8.1.12.conf.rollback-8.1.21', switched)
        previous, back = upgrade.rollback_plan(switched, '8.1.21')
        restored = upgrade.apply_plan(switched, back)
        self.assertEqual(previous, '8.1.12')
        self.assertEqual(set(restored), set(staged))
        self.assertEqual(upgrade.current_version(restored), '8.1.12')
        for case, dropins, current in (('not staged', LIVE, '8.1.12'),
                                       ('wrong current', staged, '8.0.79'),
                                       ('already parked', staged | {'zz-gateway-8.1.12.conf.rollback-8.1.21': ''}, '8.1.12')):
            with self.subTest(case), self.assertRaises(upgrade.StepError):
                upgrade.switch_plan(dropins, current, '8.1.21')
        with self.assertRaises(upgrade.StepError):
            upgrade.rollback_plan(LIVE | {'zz-gateway-8.0.30.conf.rollback-8.1.12': selector('8.0.30')}, '8.1.12')

    def test_failed_rename_undoes_the_completed_ones(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(upgrade, 'DROPINS', Path(directory)):
            for name in ('zz-gateway-8.1.12.conf', 'zz-gateway-8.1.21.conf.staged', 'zz-gateway-8.1.21.conf'):
                (Path(directory) / name).write_text(name)
            with self.assertRaises(upgrade.StepError):
                upgrade.rename_dropins([('zz-gateway-8.1.12.conf', 'zz-gateway-8.1.12.conf.rollback-8.1.21'),
                                        ('zz-gateway-8.1.21.conf.staged', 'zz-gateway-8.1.21.conf')])
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()),
                             ['zz-gateway-8.1.12.conf', 'zz-gateway-8.1.21.conf', 'zz-gateway-8.1.21.conf.staged'])

    def test_base_unit_switch_and_rollback(self):
        with patch.object(upgrade, 'systemctl_show', return_value=str(ROOT / 'config/cliproxyapi.example.service')):
            base = upgrade.base_selector()
        current, candidate = '8.1.21', '8.1.22'
        self.assertEqual(base, (current, ARGS))
        for case, initial in (('no drop-in directory', {}), ('non-selector drop-in', {'zz-config-write.conf': LIVE['zz-config-write.conf']})):
            with self.subTest(case), tempfile.TemporaryDirectory() as directory, \
                    patch.object(upgrade, 'DROPINS', Path(directory) / 'dropins'):
                self.assertEqual(upgrade.read_dropins(), {})
                if initial:
                    upgrade.DROPINS.mkdir()
                    for name, text in initial.items():
                        (upgrade.DROPINS / name).write_text(text)
                self.assertEqual(upgrade.current_version(upgrade.read_dropins(), base), current)
                upgrade.stage_dropin(current, candidate, base)
                staged = upgrade.read_dropins()
                upgrade.rename_dropins(upgrade.switch_plan(staged, current, candidate, base))
                self.assertEqual(upgrade.current_version(upgrade.read_dropins(), base), candidate)
                previous, plan = upgrade.rollback_plan(upgrade.read_dropins(), candidate, base)
                self.assertEqual(previous, current)
                self.assertEqual(upgrade.prune_plan([current, candidate], upgrade.read_dropins(), candidate, keep=1, base=base), ([], []))
                upgrade.rename_dropins(plan)
                self.assertEqual(upgrade.read_dropins(), staged)

    def test_prune_keeps_rollback_target_after_rejected_releases(self):
        for rejected in (['8.1.21'], ['8.1.21', '8.1.22']):
            with self.subTest(rejected=rejected):
                dropins = {'zz-gateway-8.1.12.conf.rollback-8.1.23': selector('8.1.12'),
                           'zz-gateway-8.1.23.conf': selector('8.1.23')}
                dropins.update({f'zz-gateway-{v}.conf.staged': selector(v) for v in rejected})
                installed = ['8.1.10', '8.1.11', '8.1.12', *rejected, '8.1.23', '8.1.24']
                versions, files = upgrade.prune_plan(installed, dropins, '8.1.23', rejected=rejected)
                self.assertEqual(versions, ['8.1.10', *rejected])
                self.assertEqual(files, [f'zz-gateway-{v}.conf.staged' for v in rejected])
                retained = {k: v for k, v in dropins.items() if k not in files}
                self.assertEqual(upgrade.rollback_plan(retained, '8.1.23')[0], '8.1.12')
        # Even two more recent, non-rejected directories cannot evict the rollback target.
        self.assertNotIn('8.1.12', upgrade.prune_plan(installed, dropins, '8.1.23')[0])

    def test_rollback_restores_rewritten_config_on_same_inode_before_restart(self):
        original = b'config-version: 8\n'
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                config = root / 'config.yaml'
                config.write_bytes(original + (b'startup-added: true\n' if changed else b''))
                config.chmod(0o660)
                saved = root / 'backup'
                (saved / 'config').mkdir(parents=True)
                source = saved / 'config/config.yaml'
                source.write_bytes(original)
                source.chmod(0o660)
                info = config.stat()
                before = {'config_sha256': hashlib.sha256(original).hexdigest()}
                dropins = {'zz-gateway-8.1.21.conf': selector('8.1.21'),
                           'zz-gateway-8.1.12.conf.rollback-8.1.21': selector('8.1.12')}
                restart = Mock(side_effect=lambda: self.assertEqual(config.read_bytes(), original))
                for context in (patch.object(upgrade, 'CONFIG', config), patch.object(upgrade, 'read_dropins', return_value=dropins),
                                patch.object(upgrade, 'rename_dropins'), patch.object(upgrade, 'restart', restart),
                                patch.object(upgrade, 'smoke'), patch.object(upgrade, 'notify')):
                    stack.enter_context(context)
                self.assertTrue(upgrade.roll_back('8.1.21', before, Mock(), {}, 'config changed', saved=saved))
                restored = config.stat()
                self.assertEqual((restored.st_ino, restored.st_uid, restored.st_gid, restored.st_mode),
                                 (info.st_ino, info.st_uid, info.st_gid, info.st_mode))
                if not changed:
                    self.assertEqual(restored.st_mtime_ns, info.st_mtime_ns)
                restart.assert_called_once_with()

    def test_baseline_records_inference_availability(self):
        for failing in (None, 'codex', 'claude'):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / 'config.yaml'
                config.write_bytes(b'baseline')
                def probe(provider):
                    if provider == failing:
                        raise upgrade.StepError('upstream quota unavailable')
                with patch.object(upgrade, 'CONFIG', config), patch.object(upgrade, 'models', return_value={'model'}), \
                        patch.object(upgrade, 'inference', side_effect=probe) as inference:
                    before = upgrade.baseline()
                self.assertEqual(before['inference'], {p: p != failing for p in upgrade.SMOKE_MODELS})
                self.assertEqual([c.args[0] for c in inference.call_args_list], ['codex', 'claude'])

    def test_smoke_skips_inference_that_failed_baseline(self):
        data = b'unchanged'
        config = Mock()
        config.__str__ = Mock(return_value='/etc/cliproxyapi/config.yaml')
        config.read_bytes.return_value = data
        config.stat.return_value = SimpleNamespace(st_mode=0o660, st_uid=0, st_gid=1234)
        rule = {'status': 502, 'match': ['server_is_overloaded'], 'action': 'stop'}
        document = {'server': {'server-id': 'server', 'kv-store': {'disabled': True}},
                    'routing': {'retry': {'request-retry': 5}},
                    'oauth': {'request-scoped-errors': {'codex': [rule], 'claude': []}}}
        # In memory: other names, defaults for what the file leaves out or empty, and a field a later version added.
        memory = {'kv-store': {'disabled': True}, 'request-retry': 5, 'max-retry-interval': 30, 'claude': {'model-level-cooling': False},
                  'oauth-request-scoped-errors': {'codex': [dict(rule, scope='model')]}}
        for failing, writable, unloaded in ((None, True, {}), ('codex', True, {}), ('claude', True, {}), (None, False, {}),
                (None, True, {'request-retry': 3}), (None, True, {'oauth-request-scoped-errors': None}),
                (None, True, {'oauth-request-scoped-errors': {'codex': [dict(rule, action='continue')]}})):
            with self.subTest(failing=failing, writable=writable, unloaded=unloaded), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                before = {'config_sha256': hashlib.sha256(data).hexdigest(), 'models': set(),
                          'inference': {p: p != failing for p in upgrade.SMOKE_MODELS}}
                for name, value in dict(CONFIG=config, AUTH=Path(directory), main_pid=Mock(return_value=123),
                        running_version=Mock(return_value='8.1.12'), wait_for=Mock(), load_yaml=Mock(return_value=document),
                        call=Mock(return_value=({'X-CPA-VERSION': '8.1.12', 'X-CPA-SERVER-ID': 'server'}, {**memory, **unloaded})),
                        systemctl_show=Mock(return_value=str(config) if writable else ''),
                        inference=Mock()).items():
                    stack.enter_context(patch.object(upgrade, name, value))
                stack.enter_context(patch.object(upgrade.pwd, 'getpwnam', return_value=SimpleNamespace(pw_gid=1234)))
                if unloaded or not writable:
                    with self.assertRaisesRegex(upgrade.StepError, 'not loaded from the config' if unloaded else 'not writable'):
                        upgrade.smoke('8.1.12', before, Mock())
                    upgrade.call.assert_called_once_with('/v0/management/config', management=True)
                    upgrade.inference.assert_not_called()
                    continue
                upgrade.smoke('8.1.12', before, Mock())
                upgrade.systemctl_show.assert_called_once_with('ReadWritePaths')
                self.assertEqual([c.args[0] for c in upgrade.inference.call_args_list],
                                 [p for p in upgrade.SMOKE_MODELS if p != failing])

    def test_sigterm_escapes_probe_retry_handlers(self):
        def stop(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
        handler = signal.signal(signal.SIGTERM, upgrade.terminated)
        try:
            for probe in (lambda: upgrade.wait_for(stop, 1, 'probe'), lambda: upgrade.inference('codex')):
                with self.subTest(probe=probe), patch.object(upgrade, 'call', side_effect=stop), \
                        patch.object(upgrade.time, 'sleep', side_effect=AssertionError('SIGTERM was swallowed')), \
                        self.assertRaises(upgrade.Terminated):
                    probe()
        finally:
            signal.signal(signal.SIGTERM, handler)

    def test_upgrade_deferrals_and_switch_exceptions(self):
        for case in ('baseline codex unavailable', 'baseline claude unavailable', 'unknown ABI', 'past second deadline',
                     'config changed', 'smoke failure', 'SIGTERM', 'success', 'gate failure', 'current unvalidated'):
            with self.subTest(case), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                opt, dropins, config = root / 'opt', root / 'dropins', root / 'config.yaml'
                (opt / '8.1.12').mkdir(parents=True)
                (opt / '8.1.12/cli-proxy-api').write_bytes(b'old')
                dropins.mkdir()
                (dropins / 'zz-gateway-8.1.12.conf').write_text(selector('8.1.12'))
                config.write_bytes(b'edited' if case == 'config changed' else b'original')
                (root / 'backup/config').mkdir(parents=True)
                (root / 'backup/config/config.yaml').write_bytes(b'original')
                before = {'config_sha256': hashlib.sha256(b'original').hexdigest(),
                          'inference': {p: case != f'baseline {p} unavailable' for p in upgrade.SMOKE_MODELS}}
                state = {}
                notify, backup, prune, wait = Mock(), Mock(return_value=root / 'backup'), Mock(), Mock(return_value=True)
                def smoke(version, *_):
                    if version == '8.1.21':
                        if case == 'smoke failure':
                            raise upgrade.StepError('probe failed')
                        if case == 'SIGTERM':
                            os.kill(os.getpid(), signal.SIGTERM)
                for name, value in dict(OPT=opt, DROPINS=dropins, CONFIG=config).items():
                    stack.enter_context(patch.object(upgrade, name, value))
                for name, value in dict(load_state=Mock(return_value=state), base_selector=Mock(return_value=('8.1.11', ARGS)),
                        running_version=Mock(return_value='8.1.12'), fetch=Mock(return_value=b'[]'),
                        choose_release=Mock(return_value=('8.1.21', {})), download=Mock(return_value=b'new'),
                        load_yaml=Mock(return_value={}), plugin_abi=Mock(return_value=1),
                        precheck=Mock(return_value=['plugin ABI unknown'] if case == 'unknown ABI' else []),
                        install=Mock(return_value=opt / '8.1.21/cli-proxy-api'), check_version_output=Mock(),
                        watcher=Mock(), wait_idle=wait, baseline=Mock(return_value=before), backup=backup,
                        restart=Mock(), smoke=Mock(side_effect=smoke), notify=notify, prune=prune,
                        save_state=Mock(), gate=Mock(side_effect=lambda name, version: name == 'signin' or version != {
                            'gate failure': '8.1.21', 'current unvalidated': '8.1.12'}.get(case))).items():
                    stack.enter_context(patch.object(upgrade, name, value))
                deadline = dt.datetime.now().astimezone() + dt.timedelta(minutes=5)
                deadlines = stack.enter_context(patch.object(upgrade, 'switch_deadline',
                        side_effect=[deadline, None if case == 'past second deadline' else deadline]))
                handler = signal.signal(signal.SIGTERM, upgrade.terminated)
                stack.callback(signal.signal, signal.SIGTERM, handler)
                args = SimpleNamespace(min_age_hours=0, version=None, dry_run=False, stage_only=False, wait_minutes=10, until='07:30')
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(upgrade.upgrade(args), 0)
                active = upgrade.current_version(upgrade.read_dropins())
                self.assertEqual(active, '8.1.21' if case in ('success', 'current unvalidated') else '8.1.12')
                self.assertEqual(state['validated'], {
                    '8.1.12': ['signin'] if case == 'current unvalidated' else ['signin', 'moves'],
                    **({} if case == 'unknown ABI' else {'8.1.21': ['signin'] if case == 'gate failure' else ['signin', 'moves']})})
                if case in ('smoke failure', 'SIGTERM'):
                    self.assertEqual(state['rejected'], ['8.1.21'])
                    self.assertEqual([c.args[0] for c in upgrade.smoke.call_args_list], ['8.1.21', '8.1.12'])
                    self.assertEqual(notify.call_args.args[1], 'rolled_back')
                elif case == 'gate failure':
                    self.assertEqual(notify.call_args.args[1:4], ('not_validated', '8.1.12', '8.1.21'))
                    self.assertNotIn('rejected', state)  # the next run checks it again
                    wait.assert_not_called()
                    upgrade.restart.assert_not_called()
                elif case == 'current unvalidated':
                    self.assertEqual([c.args[1:4] for c in notify.call_args_list],
                                     [('not_validated', '8.1.12', '8.1.12'), ('upgraded', '8.1.12', '8.1.21')])
                elif case == 'success':
                    prune.assert_called_once()
                    self.assertEqual([c.args[2] for c in deadlines.call_args_list], ['07:30', '07:30'])
                else:
                    self.assertNotIn('rejected', state)
                    notify.assert_not_called()
                    upgrade.restart.assert_not_called()
                    self.assertEqual(wait.call_count, {'unknown ABI': 0, 'config changed': 2}.get(case, 1))

    def test_running_version_is_validated_without_github(self):
        state, args = {}, SimpleNamespace(dry_run=False)
        fakes = dict(load_state=Mock(return_value=state), save_state=Mock(), read_dropins=Mock(return_value=LIVE),
                     base_selector=Mock(return_value=None), running_version=Mock(return_value='8.1.12'),
                     fetch=Mock(side_effect=OSError('no network')), gate=Mock(return_value=True))
        with patch.multiple(upgrade, **fakes), self.assertRaisesRegex(OSError, 'no network'):
            upgrade.upgrade(args)
        self.assertEqual(state['validated'], {'8.1.12': ['signin', 'moves']})

    def test_only_a_gates_own_success_line_counts(self):
        done = lambda code, stdout, stderr='': SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)
        for name, outcome, expected in (
                ('passed', done(0, '{"ok": true}\nGATE PASSED 8.1.37\n'), True),
                ('failed', done(1, 'FAIL pin\n', 'AssertionError: pin\n'), False),
                ('failed after its line', done(1, 'GATE PASSED 8.1.37\n'), False),
                ('skipped', done(0, 'SKIP: loopback port 18417 is in use\n'), False),
                ('another build answered', done(0, 'GATE PASSED 8.1.36\n'), False),
                ('timed out', subprocess.TimeoutExpired('systemd-run', 660), False),
                ('no systemd-run', FileNotFoundError(), False)):
            for gate in upgrade.GATES:
                with self.subTest(name, gate=gate), redirect_stdout(io.StringIO()), \
                        patch.object(upgrade, 'run', Mock(side_effect=[outcome])) as run:
                    self.assertIs(upgrade.gate(gate, '8.1.37'), expected)
                    command = run.call_args.args
                    self.assertEqual(command[-1], '/opt/cliproxyapi/8.1.37/cli-proxy-api')
                    # Unprivileged, off the host's loopback, away from its credentials, and bounded in time.
                    for setting in ('DynamicUser=yes', 'PrivateNetwork=yes', 'PrivateTmp=yes', 'ProtectHome=yes', 'HOME=/tmp', 'RuntimeMaxSec=600',
                                    'InaccessiblePaths=-/etc/cliproxyapi -/var/lib/cliproxyapi'):
                        self.assertIn(setting, command)
                    self.assertEqual(run.call_args.kwargs, dict(timeout=660, check=False))

    def test_validation_keeps_passes_retries_misses_and_forgets_pruned_versions(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(upgrade, 'OPT', Path(directory)), \
                patch.object(upgrade, 'save_state') as save, patch.object(upgrade, 'gate') as gate:
            (Path(directory) / '8.1.37').mkdir()
            missed, other = dict(outcome='not_validated', to='8.1.37'), dict(outcome='not_validated', to='8.1.36')
            state = {'validated': {'8.1.20': ['signin', 'moves']}, 'events': [other, missed]}
            gate.side_effect = lambda name, version: name == 'signin'
            self.assertFalse(upgrade.validate(state, '8.1.37'))
            self.assertEqual((state['validated'], state['events']), ({'8.1.37': ['signin']}, [other, missed]))
            gate.side_effect = lambda name, version: True
            self.assertTrue(upgrade.validate(state, '8.1.37'))
            self.assertEqual(state['events'], [other])  # The notice of the earlier miss goes away.
            self.assertEqual([c.args[0] for c in gate.call_args_list], ['signin', 'moves', 'moves'])
            self.assertTrue(upgrade.validate(state, '8.1.37'))
            self.assertEqual((gate.call_count, save.call_count), (3, 2))

    def test_watcher_configures_desktop_socket(self):
        user = SimpleNamespace(pw_name='operator', pw_uid=1234, pw_gid=1234, pw_dir='/home/operator')
        import site_config
        with patch.object(site_config, 'desktop', return_value=user):
            module = upgrade.watcher()
        self.assertEqual(module.SOCKET, Path(user.pw_dir) / '.codex/app-server-control/app-server-control.sock')

    def test_prune_keeps_current_two_previous_newer_and_referenced(self):
        switched = upgrade.apply_plan(LIVE | {'zz-gateway-8.1.21.conf.staged': selector('8.1.21')},
                                      upgrade.switch_plan(LIVE | {'zz-gateway-8.1.21.conf.staged': selector('8.1.21')},
                                                          '8.1.12', '8.1.21'))
        installed = ['7.3.11', '8.0.7', '8.0.43', '8.0.47', '8.0.79', '8.1.12', '8.1.21', '8.1.30']
        for case, dropins, versions, files in (
                ('live after 8.1.21', switched, ['7.3.11', '8.0.7', '8.0.43', '8.0.47'],
                 ['model-catalog-updates.conf', 'zz-gateway-8.0.43.conf.staged', 'zz-gateway-8.0.47.conf.rollback-8.0.79']),
                ('other drop-in references 8.0.7', switched | {'debug.conf': '[Service]\nExecStartPre=/opt/cliproxyapi/8.0.7/x\n'},
                 ['7.3.11', '8.0.43', '8.0.47'],
                 ['model-catalog-updates.conf', 'zz-gateway-8.0.43.conf.staged', 'zz-gateway-8.0.47.conf.rollback-8.0.79'])):
            with self.subTest(case):
                self.assertEqual(upgrade.prune_plan(installed, dropins, '8.1.21'), (versions, files))

    def test_precheck_decision(self):
        tags = b'yaml:"routing"yaml:"retry"yaml:"request-retry,omitempty"routing.retry.max-retry-interval'
        current = dict(version='8.1.12', abi=1,
                       binary=tags + b'yaml:"old-key"unsupported config-version (expected 8)')
        config = {'config-version': 8, 'routing': {'retry': {'request-retry': 5, 'max-retry-interval': 45}},
                  'plugins': {'configs': {'fast-mode-policy': {'audit': False}}}, 'old-key': 1}
        same = dict(current, version='8.1.21')
        for case, new, expected in (
                ('compatible', same, []),
                ('major bump', dict(same, version='9.0.0'), ['major version change']),
                ('config version', dict(same, binary=current['binary'].replace(b'expected 8', b'expected 9')),
                 ['config-version change']),
                ('removed keys', dict(same, binary=current['binary'].replace(b'yaml:"old-key"', b'').replace(
                    b'routing.retry.max-retry-interval', b'')),
                 ['config keys no longer recognised: old-key, routing.retry.max-retry-interval']),
                ('abi change', dict(same, abi=2), ['plugin ABI change']),
                ('abi unknown', dict(same, abi=None), ['plugin ABI unknown'])):
            with self.subTest(case):
                self.assertEqual(upgrade.precheck(config, current, new), expected)

    def test_switch_deadline(self):
        zone = dt.timezone(dt.timedelta(hours=-3))
        at = lambda h, m=0: dt.datetime(2026, 12, 12, h, m, tzinfo=zone)
        for case, now, wait, until, expected in (
                ('nightly window', at(4, 10), 180, '07:30', at(7, 10)),
                ('capped by until', at(5), 180, '07:30', at(7, 30)),
                ('missed run after morning', at(9), 180, '07:30', None),
                ('manual run', at(18), 600, None, at(18) + dt.timedelta(minutes=600))):
            with self.subTest(case):
                self.assertEqual(upgrade.switch_deadline(now, wait, until), expected)

    def test_events_deduplicate_repeated_refusals(self):
        state = {}
        self.assertTrue(upgrade.record_event(state, 'manual_needed', '8.1.12', '8.1.21', 'manual', 1))
        self.assertFalse(upgrade.record_event(state, 'manual_needed', '8.1.12', '8.1.21', 'manual', 2))
        self.assertTrue(upgrade.record_event(state, 'upgraded', '8.1.12', '8.1.21', 'done', 3))
        self.assertTrue(upgrade.record_event(state, 'upgraded', '8.1.12', '8.1.21', 'done', 4))
        # One notice per version that fails the gates, whichever version was running.
        self.assertTrue(upgrade.record_event(state, 'not_validated', '8.1.21', '8.1.22', 'gates', 5))
        self.assertFalse(upgrade.record_event(state, 'not_validated', '8.1.20', '8.1.22', 'gates', 6))
        self.assertTrue(upgrade.record_event(state, 'not_validated', '8.1.21', '8.1.23', 'gates', 7))
        self.assertEqual([e['outcome'] for e in state['events']],
                         ['manual_needed', 'upgraded', 'upgraded', 'not_validated', 'not_validated'])
        self.assertEqual(len({e['id'] for e in state['events']}), 5)


if __name__ == '__main__':
    unittest.main()
