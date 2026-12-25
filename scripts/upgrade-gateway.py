#!/usr/bin/env python3
"""Upgrade CLIProxyAPI to the newest verified stable release, side by side.

Stage the release under /opt/cliproxyapi/<version>, refuse risky releases and any that fail the
isolated sign-in and move gates, wait until the gateway is idle, switch drop-ins, smoke-test, and
roll back automatically on failure.
Results become dashboard notices through gateway-upgrade.json. Runs as root; never prints secrets.
"""
import argparse
import asyncio
import datetime as dt
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import uuid
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
REPO = 'https://api.github.com/repos/router-for-me/CLIProxyAPI/releases?per_page=30'
ABI_SOURCE = 'https://raw.githubusercontent.com/router-for-me/CLIProxyAPI/v{}/sdk/pluginabi/types.go'
ASSET = 'CLIProxyAPI_{}_linux_amd64.tar.gz'
OPT = Path('/opt/cliproxyapi')
DROPINS = Path('/etc/systemd/system/cliproxyapi.service.d')
CONFIG = Path('/etc/cliproxyapi/config.yaml')
MANAGEMENT_KEY = Path('/etc/cliproxyapi/dashboard-management-key')
AUTH = Path('/var/lib/cliproxyapi/auth')
PLUGIN_STATUS = Path('/var/lib/cliproxyapi/fast-mode-plugin-status.json')
STATE = Path('/var/lib/personal-codex-router/gateway-upgrade.json')
BACKUPS = Path('/var/lib/cliproxyapi-upgrade-backups')
LOCK = Path('/run/lock/personal-codex-router-gateway-upgrade.lock')
GATEWAY = 'http://127.0.0.1:8317'
DASHBOARD_HEALTH = 'http://127.0.0.1:8320/api/health'
KEEP_VERSIONS = 3  # the current version plus two previous ones
KEEP_BACKUPS = 3
QUIET_SECONDS = 120
POLL_SECONDS = 5
# Isolated gates behind the dashboard's sign-in and conversation moves. Each prints its success line only
# after really running, so a skip, a timeout or a broken harness never counts as a pass.
GATES = {'signin': ('gateway_replace_integration.py', '--assume-tested'), 'moves': ('gateway_upgrade_isolated.py', '--gate')}
GATE_SECONDS = 600
# A throwaway user with its own network and /tmp: no gateway, port, credential or home of this host is in reach.
SANDBOX = ('systemd-run', '--quiet', '--wait', '--pipe', '--collect', '-p', 'DynamicUser=yes', '-p', 'PrivateNetwork=yes',
           '-p', 'PrivateTmp=yes', '-p', 'ProtectHome=yes', '-p', 'InaccessiblePaths=-/etc/cliproxyapi -/var/lib/cliproxyapi',
           '-p', f'RuntimeMaxSec={GATE_SECONDS}', '-E', 'HOME=/tmp')
SMOKE_MODELS = {'codex': 'gpt-6.2-astra', 'claude': 'claude-haiku-5-5'}
# Settings the new process must have loaded: path in the config file -> path in the config it holds in memory.
# The v8 endpoint cannot tell: it reads the file back.
SETTINGS = {'server.kv-store.disabled': 'kv-store.disabled', 'routing.retry.request-retry': 'request-retry',
            'routing.retry.max-retry-interval': 'max-retry-interval',
            'routing.cooldown.transient-error-cooldown-seconds': 'transient-error-cooldown-seconds',
            'upstream.claude.model-level-cooling': 'claude.model-level-cooling',
            'oauth.request-scoped-errors.claude': 'oauth-request-scoped-errors.claude',
            'oauth.request-scoped-errors.codex': 'oauth-request-scoped-errors.codex'}
# 8.0.x strict config PATCH rejects server.server-id, which 8.1 writes; see the 8.1.12 upgrade record.
MIN_ROLLBACK = (8, 1, 0)
VERSION = r'\d{1,9}\.\d{1,9}\.\d{1,9}'
DROPIN = re.compile(rf'zz-gateway-({VERSION})\.conf(?:\.staged|\.rollback-{VERSION})?')
EXEC = re.compile(rf'ExecStart=/opt/cliproxyapi/({VERSION})/cli-proxy-api((?: .*)?)')
LOOPBACK = build_opener(ProxyHandler({}))
INTERNET = build_opener()


class StepError(Exception):
    """A failed step; the message names the step and never carries secrets."""


class Terminated(BaseException):
    """Escape probe retry handlers so a unit stop immediately enters rollback."""


def vkey(value):
    match = re.fullmatch(r'v?(' + VERSION + ')', value) if isinstance(value, str) else None
    return tuple(map(int, match.group(1).split('.'))) if match else None


def log(message):
    print(message, flush=True)


# ---- Drop-ins (pure) ----

def selector(text):
    """(version, arguments) of a drop-in that only overrides ExecStart with a gateway binary, else None."""
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith(('#', ';'))]
    match = len(lines) == 3 and lines[:2] == ['[Service]', 'ExecStart='] and EXEC.fullmatch(lines[2])
    return (match.group(1), match.group(2)) if match else None


def active_selector(dropins):
    """systemd applies drop-ins in name order, so the last ExecStart override wins."""
    names = sorted(name for name, text in dropins.items() if name.endswith('.conf') and selector(text))
    return names[-1] if names else None


def current_selector(dropins, base=None):
    name = active_selector(dropins)
    if name is None and base:
        return base
    if not name or not DROPIN.fullmatch(name):
        raise StepError('no active zz-gateway drop-in')
    return selector(dropins[name])


def current_version(dropins, base=None):
    return current_selector(dropins, base)[0]


def staged_text(new, arguments, today):
    return (f'[Service]\n# Staged by upgrade-gateway.py on {today}; activated only by its cutover.\n'
            f'ExecStart=\nExecStart=/opt/cliproxyapi/{new}/cli-proxy-api{arguments}\n')


def apply_plan(dropins, plan):
    result = dict(dropins)
    for source, target in plan:
        if source not in result or target in result:
            raise StepError(f'cannot rename {source} to {target}')
        result[target] = result.pop(source)
    return result


def switch_plan(dropins, current, new, base=None):
    plan = []
    if active_selector(dropins):
        plan.append((f'zz-gateway-{current}.conf', f'zz-gateway-{current}.conf.rollback-{new}'))
    staged = f'zz-gateway-{new}.conf.staged'
    plan.append((staged, f'zz-gateway-{new}.conf'))
    if current_version(dropins, base) != current or selector(dropins.get(staged, '')) is None:
        raise StepError('drop-ins are not in the expected staged state')
    if active_selector(apply_plan(dropins, plan)) != plan[-1][1]:
        raise StepError('the new drop-in would not win')
    return plan


def rollback_plan(dropins, current, base=None):
    """Park the current drop-in as staged and restore the one it replaced."""
    parked = [name for name in dropins if name.endswith('.conf.rollback-' + current) and DROPIN.fullmatch(name)]
    if active_selector(dropins) != f'zz-gateway-{current}.conf' or len(parked) > 1 or (not parked and not base):
        raise StepError('no parked drop-in to roll back to')
    previous = DROPIN.fullmatch(parked[0]).group(1) if parked else base[0]
    plan = [(f'zz-gateway-{current}.conf', f'zz-gateway-{current}.conf.staged')]
    if parked:
        plan.append((parked[0], f'zz-gateway-{previous}.conf'))
    if current_version(apply_plan(dropins, plan), base) != previous:
        raise StepError('the restored drop-in would not win')
    return previous, plan


def prune_plan(installed, dropins, current, keep=KEEP_VERSIONS, rejected=(), base=None):
    """Keep current, rollback target, two non-rejected older versions and newer staged releases."""
    older = sorted((v for v in installed if vkey(v) < vkey(current) and v not in rejected), key=vkey, reverse=True)
    kept = {current} | {v for v in installed if vkey(v) > vkey(current) and v not in rejected} | set(older[:keep - 1])
    kept.update(DROPIN.fullmatch(name).group(1) for name in dropins
                if DROPIN.fullmatch(name) and name.endswith('.conf.rollback-' + current))
    if base:
        kept.add(base[0])
    # Anything other than a pure selector that names a version keeps that version.
    for text in dropins.values():
        if not selector(text):
            kept.update(re.findall(rf'/opt/cliproxyapi/({VERSION})/', text))
    files = sorted(name for name, text in dropins.items() if selector(text) and selector(text)[0] not in kept)
    if active_selector(dropins) in files:
        raise StepError('refusing to prune the active drop-in')
    return sorted(set(installed) - kept, key=vkey), files


# ---- Release choice and pre-check (pure) ----

def choose_release(releases, current, now, min_age, rejected=(), pinned=None):
    """Newest stable release newer than current, old enough, not rejected (optionally one exact version)."""
    eligible = []
    for row in releases:
        if not isinstance(row, dict) or row.get('draft') is not False or row.get('prerelease') is not False:
            continue
        version = row.get('tag_name', '')
        if vkey(version) is None:
            continue
        version = version.removeprefix('v')
        try:
            published = dt.datetime.fromisoformat(row['published_at'].replace('Z', '+00:00')).timestamp()
        except (KeyError, AttributeError, ValueError):
            continue
        if (vkey(version) > vkey(current) and version not in rejected and now - published >= min_age
                and pinned in (None, version)):
            eligible.append((vkey(version), version, row))
    return max(eligible)[1:] if eligible else (None, None)


def config_paths(node, prefix=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield prefix + (str(key),)
            yield from config_paths(value, prefix + (str(key),))
    elif isinstance(node, list):
        for value in node:
            yield from config_paths(value, prefix)


def known(binary, path):
    """A config key a binary recognises: its struct tag or its full v8 path appears in the binary."""
    key = path[-1].encode()
    return b'yaml:"' + key + b'"' in binary or b'yaml:"' + key + b',' in binary or '.'.join(path).encode() in binary


def precheck(config, current, new):
    """Reasons an automatic cutover is unsafe. current/new: dict(version, binary bytes, abi or None)."""
    reasons = []
    if vkey(new['version'])[0] != vkey(current['version'])[0]:
        reasons.append('major version change')
    expected = re.search(rb'unsupported config-version \(expected (\d+)\)', new['binary'])
    if not expected or int(expected.group(1)) != config.get('config-version'):
        reasons.append('config-version change')
    removed = sorted({'.'.join(p) for p in config_paths(config) if known(current['binary'], p)
                      and not known(new['binary'], p)})
    if removed:
        reasons.append('config keys no longer recognised: ' + ', '.join(removed))
    if current['abi'] is None or current['abi'] != new['abi']:
        reasons.append('plugin ABI change' if None not in (current['abi'], new['abi']) else 'plugin ABI unknown')
    return reasons


def switch_deadline(now, wait_minutes, until=None):
    """Latest local time to start a switch; None when already outside the until window."""
    deadline = now + dt.timedelta(minutes=wait_minutes)
    if until:
        hour, minute = map(int, until.split(':'))
        end = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if end <= now:
            return None
        deadline = min(deadline, end)
    return deadline


def record_event(state, outcome, frm, to, message, now, urgency='normal'):
    """Append one notice-worthy event; the same outcome for the same versions is recorded once."""
    events = state.setdefault('events', [])
    if outcome in ('manual_needed', 'failed') and any(
            e.get('outcome') == outcome and e.get('from') == frm and e.get('to') == to for e in events):
        return False
    if outcome == 'not_validated' and any(e.get('outcome') == outcome and e.get('to') == to for e in events):
        return False
    identity = hashlib.sha256(f'{outcome}:{frm}:{to}:{now}'.encode()).hexdigest()[:24]
    events.append(dict(id=identity, at=now, outcome=outcome, urgency=urgency, message=message, **{'from': frm, 'to': to}))
    state['events'] = events[-20:]
    return True


# ---- Live helpers ----

def watcher():
    """The model-access watcher's daemon query and catalog refresh, shared rather than copied."""
    spec = importlib.util.spec_from_file_location('watch_model_access', HERE / 'watch-model-access.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.configure(module.site_config.desktop())
    return module


def load_yaml(path=CONFIG):
    import yaml
    return yaml.safe_load(path.read_bytes())


def dig(data, path):
    for part in path.split('.'):
        data = data[part] if isinstance(data, dict) and part in data else None
    return data


def holds(loaded, wanted):
    """Whether memory has everything the file defines; a later version may report fields of its own."""
    if isinstance(wanted, dict):
        return isinstance(loaded, dict) and all(holds(loaded.get(key), value) for key, value in wanted.items())
    if isinstance(wanted, list):
        return isinstance(loaded, list) and len(loaded) == len(wanted) and all(map(holds, loaded, wanted))
    return loaded == wanted


def not_loaded(config, loaded):
    """SETTINGS the file defines and memory lacks. One the file leaves out or empty has its default there."""
    return [path for path, key in SETTINGS.items()
            if dig(config, path) not in (None, [], {}) and not holds(dig(loaded, key), dig(config, path))]


def run(*command, timeout=120, check=True):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=check)


def systemctl_show(prop, unit='cliproxyapi.service'):
    return run('systemctl', 'show', unit, '-p', prop, '--value').stdout.strip()


def main_pid():
    pid = systemctl_show('MainPID')
    return int(pid) if pid.isdigit() and pid != '0' else None


def running_version():
    pid = main_pid()
    if not pid:
        return None
    match = re.fullmatch(rf'/opt/cliproxyapi/({VERSION})/cli-proxy-api', os.readlink(f'/proc/{pid}/exe'))
    return match.group(1) if match else None


def read_dropins():
    return {path.name: path.read_text() for path in DROPINS.glob('*') if path.is_file()}


def base_selector():
    """The base unit remains the rollback target on installations without a gateway drop-in."""
    section = None
    command = None
    for line in Path(systemctl_show('FragmentPath')).read_text().splitlines():
        line = line.strip()
        if line.startswith('['):
            section = line
        elif section == '[Service]' and line.startswith('ExecStart='):
            command = EXEC.fullmatch(line)
    return (command.group(1), command.group(2)) if command else None


def rename_dropins(plan):
    """Rename in order; undo the completed renames if one fails, so no half-switched state remains."""
    done = []
    try:
        for source, target in plan:
            if (DROPINS / target).exists():
                raise StepError(f'{target} already exists')
            done.append((source, target))
            (DROPINS / source).rename(DROPINS / target)
            log(f'Renamed {source} -> {target}')
    except BaseException:
        for source, target in reversed(done):
            if (DROPINS / target).exists():
                (DROPINS / target).rename(DROPINS / source)
        raise


def describe(error):
    """StepError messages are ours; other exceptions are named by type only, so nothing secret is logged."""
    return str(error) if isinstance(error, (StepError, Terminated)) else type(error).__name__


def fetch(url, limit, accept=None):
    headers = {'User-Agent': 'personal-codex-router-gateway-upgrade'}
    if accept:
        headers.update({'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28'})
    with INTERNET.open(Request(url, headers=headers), timeout=60) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise StepError('download too large: ' + url)
    return data


def plugin_abi(version):
    try:
        match = re.search(rb'ABIVersion uint32 = (\d+)', fetch(ABI_SOURCE.format(version), 100_000))
        return int(match.group(1)) if match else None
    except (OSError, StepError):
        return None


def call(path, body=None, *, management=False, method=None, timeout=90):
    """(headers, JSON) from the local gateway with the management or first client key."""
    key = MANAGEMENT_KEY.read_text().strip() if management else load_yaml()['access']['api-keys'][0]
    request = Request(GATEWAY + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                      headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                               'session_id': str(uuid.uuid4()), 'Connection': 'close'})
    with LOOPBACK.open(request, timeout=timeout) as response:
        return response.headers, json.loads(response.read(16 * 1024 * 1024))


def models():
    _, payload = call('/v1/models', timeout=20)
    return {m['id'] for m in payload.get('data', []) if m.get('owned_by') in ('openai', 'anthropic')}


def wait_for(check, seconds, step, interval=1.0):
    deadline = time.monotonic() + seconds
    while True:
        try:
            if check():
                return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise StepError(step)
        time.sleep(interval)


def management_up():
    try:
        LOOPBACK.open(GATEWAY + '/v0/management/config', timeout=5)
    except HTTPError as error:
        return error.code == 401
    return False


def in_flight():
    return int(call('/v8/management/observability/requests/in-flight', management=True, timeout=10)[1]['in_flight'])


def codex_idle(module):
    """No loaded Codex daemon thread is running; a stopped daemon counts as idle."""
    snapshot = asyncio.run(module.daemon_snapshot())
    return not snapshot['running'] or snapshot['idle']


def wait_idle(deadline, module):
    """No request in flight for QUIET_SECONDS and no Codex turn running; fails closed on errors."""
    quiet_since = None
    while dt.datetime.now().astimezone() < deadline:
        try:
            busy = in_flight() > 0
        except Exception:
            busy = True
        now = time.monotonic()
        if busy:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = now
        elif now - quiet_since >= QUIET_SECONDS:
            try:
                if codex_idle(module) and dt.datetime.now().astimezone() < deadline:
                    return True
            except Exception:
                pass
            quiet_since = None
        time.sleep(POLL_SECONDS)
    return False


def gate(name, version):
    """Whether one isolated gate ran and passed on an installed version."""
    script, option = GATES[name]
    try:
        result = run(*SANDBOX, '/usr/bin/python3', str(HERE / 'tests' / script), option,
                     '--binary', str(OPT / version / 'cli-proxy-api'), timeout=GATE_SECONDS + 60, check=False)
        passed = result.returncode == 0 and f'GATE PASSED {version}' in result.stdout.splitlines()
        detail = ' | '.join((result.stdout + result.stderr).splitlines()[-3:])[-600:]
    except (OSError, subprocess.SubprocessError) as error:
        passed, detail = False, describe(error)
    log(f'Isolated {name} gate on {version}: ' + ('passed' if passed else 'NOT passed: ' + detail))
    return passed


def validate(state, version):
    """Run the gates this version has not passed yet, recording each pass for the dashboard; True when it has them all."""
    validated = {v: names for v, names in state.get('validated', {}).items() if (OPT / v).exists()}
    validated[version] = [name for name in GATES if name in validated.get(version, []) or gate(name, version)]
    passed = len(validated[version]) == len(GATES)
    # A later pass withdraws the notice of the earlier miss.
    events = [e for e in state.get('events', []) if not (passed and e.get('outcome') == 'not_validated' and e.get('to') == version)]
    if (validated, events) != (state.get('validated'), state.get('events', [])):
        state.update(validated=validated, events=events)
        save_state(state)
    return passed


# ---- State ----

def load_state():
    try:
        value = json.loads(STATE.read_text())
        return value if isinstance(value, dict) and value.get('version') == 1 else {'version': 1}
    except (OSError, ValueError):
        return {'version': 1}


def save_state(state):
    owner = pwd.getpwnam('cliproxyapi')
    fd, name = tempfile.mkstemp(prefix='.gateway-upgrade-', dir=STATE.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            os.fchown(stream.fileno(), owner.pw_uid, owner.pw_gid)  # the dashboard reads it as cliproxyapi
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, STATE)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def notify(state, outcome, frm, to, message, urgency='normal'):
    log(message)
    if record_event(state, outcome, frm, to, message, time.time(), urgency):
        save_state(state)


# ---- Steps ----

def download(release, version, scratch):
    """Verify the archive against checksums.txt and both GitHub asset digests; return the binary bytes."""
    assets = {a.get('name'): a for a in release.get('assets', []) if isinstance(a, dict)}
    name = ASSET.format(version)
    files = {}
    for asset_name, limit in (('checksums.txt', 1_000_000), (name, 300_000_000)):
        asset = assets.get(asset_name)
        if not asset or not str(asset.get('digest', '')).startswith('sha256:'):
            raise StepError(f'{asset_name} or its GitHub digest is missing')
        data = fetch(asset['browser_download_url'], limit)
        if hashlib.sha256(data).hexdigest() != asset['digest'].removeprefix('sha256:'):
            raise StepError(f'{asset_name} does not match its GitHub digest')
        (scratch / asset_name).write_bytes(data)
        files[asset_name] = data
    listed = {parts[1].lstrip('*'): parts[0] for parts in
              (line.split() for line in files['checksums.txt'].decode().splitlines()) if len(parts) == 2}
    if listed.get(name) != hashlib.sha256(files[name]).hexdigest():
        raise StepError(f'{name} does not match checksums.txt')
    with tarfile.open(fileobj=io.BytesIO(files[name]), mode='r:gz') as archive:
        members = [m for m in archive.getmembers() if m.isfile() and Path(m.name).name == 'cli-proxy-api']
        if len(members) != 1:
            raise StepError('archive does not contain exactly one cli-proxy-api')
        binary = archive.extractfile(members[0]).read()
    log(f'Verified {name} (sha256 {hashlib.sha256(files[name]).hexdigest()})')
    return binary


def check_version_output(path, version):
    result = run('setpriv', '--reuid=nobody', '--regid=nogroup', '--clear-groups', str(path), '-h',
                 timeout=15, check=False)
    if f'CLIProxyAPI Version: {version},' not in result.stdout + result.stderr:
        raise StepError(f'{path} does not report version {version}')


def install(version, binary):
    directory = OPT / version
    target = directory / 'cli-proxy-api'
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != hashlib.sha256(binary).hexdigest():
            raise StepError(f'{target} exists but differs from the verified release')
        return target
    directory.mkdir(mode=0o755, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.cli-proxy-api-', dir=directory)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(binary)
        os.fchmod(stream.fileno(), 0o755)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(name, target)
    log(f'Installed {target} (sha256 {hashlib.sha256(binary).hexdigest()})')
    return target


def stage_dropin(current, new, base=None):
    dropins = read_dropins()
    arguments = current_selector(dropins, base)[1]
    DROPINS.mkdir(mode=0o755, exist_ok=True)
    staged = DROPINS / f'zz-gateway-{new}.conf.staged'
    if staged.exists():
        if selector(staged.read_text()) != (new, arguments):
            raise StepError(f'{staged.name} exists with a different command')
        return
    staged.write_text(staged_text(new, arguments, dt.date.today().isoformat()))
    staged.chmod(0o644)
    log(f'Staged {staged.name} (ignored by systemd until the switch)')


def backup(new):
    """The regular verified backup, plus a private copy of config, auth and drop-ins with hashes."""
    result = run('systemctl', 'start', 'personal-codex-router-backup.service', timeout=600, check=False)
    if result.returncode:
        raise StepError('regular router backup failed')
    target = BACKUPS / f'auto-cutover-{new}-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}'
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    target.mkdir(mode=0o700)
    for source, name in ((CONFIG.parent, 'config'), (AUTH, 'auth'), (DROPINS, 'dropins')):
        run('cp', '-a', str(source), str(target / name))
    (target / 'effective-unit.txt').write_text(run('systemctl', 'cat', 'cliproxyapi.service').stdout)
    hashes = {str(p.relative_to(target)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in sorted(target.rglob('*')) if p.is_file()}
    (target / 'sha256.json').write_text(json.dumps(hashes, indent=2))
    for old in sorted(BACKUPS.glob('auto-cutover-*'), key=lambda p: p.stat().st_mtime)[:-KEEP_BACKUPS]:
        shutil.rmtree(old)
    log(f'Backed up to {target}')
    return target


def baseline():
    """What the smoke test compares against; an unreachable gateway leaves the model list empty."""
    try:
        listed = models()
    except Exception:
        listed = set()
    probes = {}
    for provider in SMOKE_MODELS:
        try:
            inference(provider)
            probes[provider] = True
        except Exception as error:
            probes[provider] = False
            log(f'Baseline probe failed ({describe(error)})')
    return {'config_sha256': hashlib.sha256(CONFIG.read_bytes()).hexdigest(), 'models': listed, 'inference': probes}


def restore_config(before, saved):
    """Undo startup rewrites on the watched inode, restoring the backup's owner and mode."""
    original = CONFIG.read_bytes()
    if hashlib.sha256(original).hexdigest() == before['config_sha256']:
        return
    import gateway_config
    source = saved / 'config' / CONFIG.name
    candidate = source.read_bytes()
    if hashlib.sha256(candidate).hexdigest() != before['config_sha256']:
        raise StepError('config backup does not match the baseline')
    gateway_config.write_same_inode(CONFIG, candidate, original)
    info = source.stat()
    os.chown(CONFIG, info.st_uid, info.st_gid)
    CONFIG.chmod(info.st_mode & 0o777)
    log('Restored config.yaml from this run\'s backup on the same inode')


def restart():
    try:  # drain the in-memory usage queue first
        run('systemctl', 'start', 'personal-codex-router-usage.service', timeout=180, check=False)
    except subprocess.TimeoutExpired:
        log('Usage drain timed out; restarting anyway')
    run('systemctl', 'daemon-reload')
    run('systemctl', 'restart', 'cliproxyapi.service', timeout=180)


def inference(provider):
    model = SMOKE_MODELS[provider]
    for attempt in range(2):
        try:
            if provider == 'codex':
                _, result = call('/v1/responses', {'model': model, 'input': 'Reply only UPGRADE_OK.', 'stream': False,
                                                   'reasoning': {'effort': 'low'}})
                text = ' '.join(c.get('text', '') for o in result.get('output', []) for c in o.get('content') or [])
                ok = result.get('status') == 'completed' and 'UPGRADE_OK' in text
            else:
                _, result = call('/v1/messages', {'model': model, 'max_tokens': 32, 'stream': False,
                                                  'messages': [{'role': 'user', 'content': 'Reply only UPGRADE_OK.'}]})
                ok = any('UPGRADE_OK' in c.get('text', '') for c in result.get('content', []))
            if ok:
                return
        except Exception:
            pass
        time.sleep(5)
    raise StepError(f'{provider} inference ({model})')


def smoke(version, before, module):
    """Every check the cutover needs; raises StepError naming the first failure."""
    wait_for(management_up, 60, 'management did not answer within 60 s')
    pid = main_pid()
    if running_version() != version:
        raise StepError(f'running binary is not {version}')
    headers, loaded = call('/v0/management/config', management=True)
    config = load_yaml()
    if headers.get('X-CPA-VERSION') != version:
        raise StepError('management reports another version')
    if hashlib.sha256(CONFIG.read_bytes()).hexdigest() != before['config_sha256']:
        raise StepError('config.yaml changed across the restart')
    info = CONFIG.stat()
    if (info.st_mode & 0o777, info.st_uid, info.st_gid) != (0o660, 0, pwd.getpwnam('cliproxyapi').pw_gid):
        raise StepError('config.yaml owner or mode changed')
    if not dig(config, 'server.server-id') or headers.get('X-CPA-SERVER-ID') != dig(config, 'server.server-id'):
        raise StepError('server.server-id missing or not in use')
    if dig(config, 'server.kv-store.disabled') is not True or (AUTH / 'kv.db').exists():
        raise StepError('local KV is not disabled')
    if missing := not_loaded(config, loaded):
        raise StepError('settings not loaded from the config: ' + ', '.join(missing))
    if str(CONFIG) not in systemctl_show('ReadWritePaths').split():
        raise StepError('config.yaml is not writable in the gateway unit')
    wait_for(lambda: before['models'] <= models(), 30, 'models listed before the switch are missing')
    for provider in ('codex', 'claude'):
        if before['inference'][provider]:
            inference(provider)
    wait_for(lambda: json.loads(PLUGIN_STATUS.read_text()).get('pid') == pid, 30, 'plugin status not refreshed by the new process')
    try:
        module.refresh_router_catalogs()
    except Exception:
        raise StepError('overlay catalogs not honoured') from None
    wait_for(lambda: dashboard_gateway() == 'healthy', 120, 'dashboard does not report a healthy gateway', 2)
    log(f'Smoke test passed on {version}')


def dashboard_gateway():
    request = Request(DASHBOARD_HEALTH, headers={'X-Router-Request': '1'})
    with LOOPBACK.open(request, timeout=10) as response:
        return json.load(response)['health']['gateway']['status']


def prune(current, rejected=(), base=None):
    installed = [p.name for p in OPT.iterdir() if p.is_dir() and vkey(p.name)]
    versions, files = prune_plan(installed, read_dropins(), current, rejected=rejected, base=base)
    running = running_version()
    for name in files:
        (DROPINS / name).unlink()
        log(f'Pruned drop-in {name}')
    if files:
        run('systemctl', 'daemon-reload')
    for version in versions:
        if version != running:
            shutil.rmtree(OPT / version)
            log(f'Pruned {OPT / version}')


def roll_back(current, before, module, state, reason, manual=False, saved=None, base=None):
    handler = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    state.setdefault('rejected', [])
    if current not in state['rejected']:
        state['rejected'].append(current)
    previous = 'the previous version'
    try:
        previous, plan = rollback_plan(read_dropins(), current, base)
        rename_dropins(plan)
        if saved is not None:
            try:
                restore_config(before, saved)
            except Exception as error:  # still restart the previous version; its smoke test reports the config
                log(f'Config restore failed ({describe(error)}); restarting {previous} anyway')
        restart()
        smoke(previous, before, module)
    except BaseException as error:
        notify(state, 'rollback_failed', current, previous, f'Gateway {current} failed ({reason}) and the rollback to '
               f'{previous} also failed ({describe(error)}); check the gateway now', 'critical')
        return False
    finally:
        signal.signal(signal.SIGTERM, handler)
    if manual:
        notify(state, 'rolled_back', current, previous, f'Gateway rolled back to {previous} by hand; {current} will not be retried')
    else:
        notify(state, 'rolled_back', current, previous,
               f'Gateway {current} failed its smoke test ({reason}); rolled back to {previous}', 'critical')
    return True


def upgrade(args):
    state = load_state()
    dropins = read_dropins()
    base = base_selector()
    current = current_version(dropins, base)
    if running_version() not in (None, current):
        raise StepError('the running binary does not match the active drop-in')
    if not args.dry_run and not validate(state, current):
        notify(state, 'not_validated', current, current, f'Gateway {current} did not pass the isolated sign-in and move '
               'checks; dashboard sign-in or conversation moves may stay off')
    releases = json.loads(fetch(REPO, 2_000_000, 'application/vnd.github+json'))
    new, release = choose_release(releases, current, time.time(), args.min_age_hours * 3600,
                                  state.get('rejected', []), args.version)
    if not new:
        log(f'Gateway {current} is current (no eligible newer stable release)')
        return 0
    log(f'Selected {new} (running {current})')
    with tempfile.TemporaryDirectory(prefix='gateway-upgrade-', dir='/var/tmp') as scratch:
        try:
            binary = download(release, new, Path(scratch))
        except (OSError, ValueError, tarfile.TarError, StepError) as error:
            notify(state, 'failed', current, new, f'Gateway {new} could not be downloaded and verified ({error})')
            return 1
        reasons = precheck(load_yaml(), dict(version=current, binary=(OPT / current / 'cli-proxy-api').read_bytes(),
                                             abi=plugin_abi(current)),
                           dict(version=new, binary=binary, abi=plugin_abi(new)))
        if args.dry_run:
            staged = dropins | {f'zz-gateway-{new}.conf.staged': staged_text(
                new, current_selector(dropins, base)[1], 'dry-run')}
            plan = switch_plan(staged, current, new, base)
            installed = {p.name for p in OPT.iterdir() if p.is_dir() and vkey(p.name)} | {new}
            log('Dry run: pre-check ' + ('passed' if not reasons else 'refuses: ' + '; '.join(reasons)))
            log(f'Dry run: would rename {plan}')
            log('Dry run: after success would prune versions %s and drop-ins %s'
                % prune_plan(installed, apply_plan(staged, plan), new, rejected=state.get('rejected', []), base=base))
            return 0
        path = install(new, binary)
        del binary  # ~85 MB; the wait below can last hours
    check_version_output(path, new)
    stage_dropin(current, new, base)
    refusals = [reason for reason in reasons if reason != 'plugin ABI unknown']
    if refusals:
        notify(state, 'manual_needed', current, new, f'Gateway {new} needs a manual upgrade: {"; ".join(refusals)}')
        return 0
    if reasons:
        log(f'Plugin ABI could not be read; {new} stays staged for the next run')
        return 0
    log('Pre-check passed')
    if not validate(state, new):
        notify(state, 'not_validated', current, new, f'Gateway {new} did not pass the isolated sign-in and move checks; '
               f'staying on {current} and checking again on the next run')
        return 0
    if args.stage_only:
        return 0
    deadline = switch_deadline(dt.datetime.now().astimezone(), args.wait_minutes, args.until)
    if deadline is None:
        log(f'Outside the switch window (until {args.until}); {new} stays staged for the next run')
        return 0
    module = watcher()
    log(f'Waiting until {deadline:%Y-%m-%d %H:%M} for {QUIET_SECONDS} s without in-flight requests')
    if not wait_idle(deadline, module):
        log(f'The gateway never went idle; {new} stays staged for the next run')
        return 0
    before = baseline()
    if not all(before['inference'].values()):
        log(f'Baseline inference unavailable; {new} stays staged for the next run')
        return 0
    saved = backup(new)
    deadline = switch_deadline(dt.datetime.now().astimezone(), 10, args.until)
    if deadline is None or not wait_idle(deadline, module):
        log(f'Activity resumed during the backup; {new} stays staged for the next run')
        return 0
    # A config write since the baseline (dashboard, move, management) would fail the smoke test
    # and be undone by the rollback's restore, so wait for the next run instead.
    if {hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (CONFIG, saved / 'config' / CONFIG.name)} != {before['config_sha256']}:
        log(f'config.yaml changed during the backup window; {new} stays staged for the next run')
        return 0
    try:
        rename_dropins(switch_plan(read_dropins(), current, new, base))
        restart()
        smoke(new, before, module)
    except BaseException as error:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second SIGTERM must not skip the rollback
        if active_selector(read_dropins()) != f'zz-gateway-{new}.conf':
            raise
        log(f'Smoke test failed: {describe(error)}; rolling back to {current}')
        return 0 if roll_back(new, before, module, state, describe(error), saved=saved, base=base) else 1
    notify(state, 'upgraded', current, new, f'Gateway upgraded to {new} (from {current}); smoke test passed')
    try:
        prune(new, state.get('rejected', []), base)
    except Exception as error:
        log(f'Pruning old versions failed ({describe(error)}); they stay until the next upgrade')
    return 0


def manual_rollback():
    state = load_state()
    base = base_selector()
    current = current_version(read_dropins(), base)
    previous, _ = rollback_plan(read_dropins(), current, base)
    if vkey(previous) < MIN_ROLLBACK:
        raise StepError(f'{previous} rejects server.server-id; follow docs/gateway-upgrade-8.1.12-2026-12-02.md')
    log(f'Rolling back {current} -> {previous}')
    before = baseline()
    before['models'] = set()  # the older version need not list models only the newer one knows
    return 0 if roll_back(current, before, watcher(), state, 'manual', manual=True, base=base) else 1


def terminated(signum, frame):
    raise Terminated('terminated by SIGTERM')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dry-run', action='store_true', help='Download and pre-check in scratch only; change nothing')
    parser.add_argument('--stage-only', action='store_true', help='Install and stage the release, then stop before switching')
    parser.add_argument('--rollback', action='store_true', help='Switch back to the previous version now and smoke-test it')
    parser.add_argument('--version', help='Upgrade only to this exact stable version')
    parser.add_argument('--min-age-hours', type=float, default=24, help='Skip releases younger than this (default 24)')
    parser.add_argument('--wait-minutes', type=int, default=180, help='How long to wait for an idle gateway (default 180)')
    parser.add_argument('--until', help='Local HH:MM after which no switch starts (timer runs use 07:30)')
    args = parser.parse_args()
    if args.until and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', args.until):
        parser.error('--until must be HH:MM')
    if os.geteuid() != 0:
        parser.error('run as root')
    os.umask(0o022)
    signal.signal(signal.SIGTERM, terminated)
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log('Another gateway upgrade is running; leaving it to finish')
            return 0
        try:
            return manual_rollback() if args.rollback else upgrade(args)
        except (Terminated, StepError, OSError, ValueError, subprocess.SubprocessError) as error:
            log(f'Gateway upgrade stopped: {describe(error)}')
            return 1


if __name__ == '__main__':
    raise SystemExit(main())
