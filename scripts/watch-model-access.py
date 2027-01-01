#!/usr/bin/env python3
"""Check account model access, overlay new Codex models on the gateway catalog, refresh idle Codex services."""
import asyncio
import base64
import copy
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import site_config

STATE = Path('/var/lib/codex-router-model-access')
CREDIT_CONTROLS = Path('/var/lib/personal-codex-router/credit-spending-controls.json')
# Desktop user paths; configure() derives them from site.json. Steps whose
# files or units are absent (shared client, daemon, user catalog) are skipped.
USER = USER_UID = USER_GID = USER_BASE = USER_CATALOG = USER_CATALOG_UNIT = None
CONFIG = SOCKET = CODEX_PACKAGE = GATEWAY_ENV_FILE = GATEWAY_ENV_OWNER = None
MANAGEMENT_KEY = Path('/etc/cliproxyapi/dashboard-management-key')
AUTH_DIR = Path('/var/lib/cliproxyapi/auth')
MAX_BYTES = 16 * 1024 * 1024
# Overlay catalogs the gateway reads through models.catalog / models.codex-catalog.
CATALOG = Path('/var/lib/codex-router-model-catalog')
UPSTREAM = {
    'models.json': ('https://raw.githubusercontent.com/router-for-me/models/refs/heads/main/models.json',
                    'https://models.router-for.me/models.json'),
    'codex_client_models.json': (
        'https://raw.githubusercontent.com/router-for-me/models/refs/heads/main/codex_client_models.json',
        'https://models.router-for.me/codex_client_models.json'),
}
CODEX_CHANNELS = ('codex-free', 'codex-team', 'codex-plus', 'codex-pro')
# Anthropic's model list, read through a connected Claude account.
CLAUDE_MODELS = 'https://api.anthropic.com/v1/models?limit=1000'
# Same plan-to-channel choice the gateway makes per account (unknown plans use codex-pro).
PLAN_CHANNELS = {'free': 'codex-free', 'team': 'codex-team', 'business': 'codex-team', 'go': 'codex-team',
                 'plus': 'codex-plus', 'pro': 'codex-pro', 'prolite': 'codex-pro', 'promax': 'codex-pro'}


class WatchError(ValueError):
    """A failed watcher check. Its message is a fixed string with no account data, so the journal shows it."""


GATEWAY_ENV_NAME = 'PERSONAL_CODEX_GATEWAY_API_KEY'


def configure(user):
    global USER, USER_UID, USER_GID, USER_BASE, USER_CATALOG, USER_CATALOG_UNIT
    global CONFIG, SOCKET, CODEX_PACKAGE, GATEWAY_ENV_FILE, GATEWAY_ENV_OWNER
    USER, USER_UID, USER_GID, USER_BASE = user.pw_name, user.pw_uid, user.pw_gid, Path(user.pw_dir)
    USER_CATALOG = USER_BASE / '.local/share/codex-router-models/models.json'
    USER_CATALOG_UNIT = USER_BASE / '.config/systemd/user/codex-router-model-catalog.service'
    CONFIG = USER_BASE / '.local/share/codex-shared-client/codex-home/config.toml'
    SOCKET = USER_BASE / '.codex/app-server-control/app-server-control.sock'
    CODEX_PACKAGE = USER_BASE / '.codex/packages/standalone/current/codex-package.json'
    GATEWAY_ENV_FILE = USER_BASE / '.config/personal-codex-router/codex-client.env'
    GATEWAY_ENV_OWNER = USER_UID


def gateway_file_value():
    """Read the canonical file as data, never shell code; never log its contents."""
    import stat
    try:
        fd = os.open(GATEWAY_ENV_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        parent = GATEWAY_ENV_FILE.parent.stat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != GATEWAY_ENV_OWNER
                or stat.S_IMODE(parent.st_mode) != 0o700
                or parent.st_uid != GATEWAY_ENV_OWNER):
            raise WatchError('Unsafe gateway environment file permissions')
        raw = stream.read(65537)
    prefix = (GATEWAY_ENV_NAME + '=').encode('ascii')
    if len(raw) > 65536 or not raw.startswith(prefix) or not raw.endswith(b'\n'):
        raise WatchError('Invalid gateway environment file')
    value = raw[len(prefix):-1]
    if not value or any(byte <= 32 or byte == 127 for byte in value):
        raise WatchError('Invalid gateway environment file')
    try:
        return value.decode('utf-8')
    except UnicodeError:
        raise WatchError('Invalid gateway environment file') from None


def gateway_variable(name, environ):
    value = environ.get(name)
    if value:
        return value
    if name == GATEWAY_ENV_NAME:
        return gateway_file_value()
    return None


def gateway_child_env():
    env = dict(os.environ)
    if not env.get(GATEWAY_ENV_NAME):
        value = gateway_file_value()
        if value:
            env[GATEWAY_ENV_NAME] = value
    return env


def gateway_headers(provider):
    """Retain custom headers and select gateway auth in migration order."""
    headers = dict(provider.get('http_headers', {}))
    # Match Codex: a set mapped variable overrides a static header of the same
    # name (case-insensitive). A broken key file only falls back to a static
    # header that is still present; with no static header it still fails.
    for header, name in provider.get('env_http_headers', {}).items():
        same = [key for key, value in headers.items()
                if key.lower() == header.lower() and value]
        try:
            value = gateway_variable(name, os.environ)
        except ValueError:
            if same:
                continue
            raise
        if value:
            for key in [key for key in headers if key.lower() == header.lower()]:
                del headers[key]
            headers[header] = value
    if any(key.lower() == 'x-api-key' and value for key, value in headers.items()):
        return headers
    token = provider.get('experimental_bearer_token')
    if not token and provider.get('env_key'):
        token = gateway_variable(provider['env_key'], os.environ)
    if token:
        headers['Authorization'] = 'Bearer ' + token
    return headers


def read_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def atomic_json(path, data, mode=0o640):
    content = json.dumps(data, sort_keys=True) + '\n'
    if path.exists() and path.read_text() == content:
        return
    name = None
    try:
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as temp:
            name = temp.name
            os.fchmod(temp.fileno(), mode)
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def request_json(url, headers, body=None, timeout=30):
    request = Request(url, headers=headers,
                      data=json.dumps(body).encode() if body is not None else None)
    with urlopen(request, timeout=timeout) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise WatchError('Response is too large')
    return json.loads(raw)


def management(path, body=None, prefix='/v0/management', timeout=30):
    return request_json('http://127.0.0.1:8317' + prefix + path,
                        {'Authorization': 'Bearer ' + MANAGEMENT_KEY.read_text().strip(),
                         'Content-Type': 'application/json', 'Connection': 'close'}, body, timeout)


def as_user(command, timeout=60):
    env = dict(os.environ,
               XDG_RUNTIME_DIR=f'/run/user/{USER_UID}',
               DBUS_SESSION_BUS_ADDRESS=f'unix:path=/run/user/{USER_UID}/bus')
    result = subprocess.run(
        command, env=env, user=USER_UID, group=USER_GID,
        extra_groups=os.getgrouplist(USER, USER_GID),
        capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode and command[:3] == ['/usr/bin/systemctl', '--user', 'start']:
        print('User catalog service could not start: ' + result.stderr.strip()[:1500])
    return result


def notify(title, message):
    try:
        # gdbus, not notify-send: Ubuntu's notify-send AppArmor profile denies the
        # session bus from this unit's private mount namespace ("disconnected path").
        result = as_user(['/usr/bin/gdbus', 'call', '--session', '--dest', 'org.freedesktop.Notifications',
                          '--object-path', '/org/freedesktop/Notifications',
                          '--method', 'org.freedesktop.Notifications.Notify',
                          '"Codex models"', '0', '""', json.dumps(title, ensure_ascii=False),
                          json.dumps(message, ensure_ascii=False), '[]', "{'urgency': <byte 1>}", '15000'],
                         timeout=10)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def account_metadata(file):
    meta = file.get('id_token') or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(base64.urlsafe_b64decode(meta.split('.')[1] + '==='))
        except (ValueError, IndexError):
            meta = {}
    return meta if isinstance(meta, dict) else {}


def needs_pause_catalog(email, identity, plan):
    """Keep a verified credit reserve's model list current without enabling it."""
    import stat
    if not email or not plan:
        return False
    try:
        fd = os.open(CREDIT_CONTROLS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            choice = json.loads(stream.read(1024 * 1024))['accounts'][email]
        pause = choice['paused']
        return choice['spend_credits'] is True and pause['access_identity'] == identity
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def fetch_accounts(cache, version):
    files = [file for file in management('/auth-files').get('files', [])
             if file.get('type') == 'codex']
    if not any(not f.get('disabled') for f in files):
        raise WatchError('No enabled Codex accounts')
    accounts = []
    for file in files:
        key = hashlib.sha256(str(file['auth_index']).encode()).hexdigest()[:16]
        previous = cache.get(key, {})
        # Match account_access.identity without importing dashboard code into
        # the root watcher. Reused auth indexes must not inherit a 304 result.
        token = file.get('id_token')
        subject = (token.get('chatgpt_account_id') if isinstance(token, dict) else None) or file.get('chatgpt_account_id')
        fields = [file.get(k) for k in ('name', 'auth_index', 'email')]
        fields.append(subject if isinstance(subject, str) else None)
        identity = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        plan = token.get('plan_type') if isinstance(token, dict) else None
        if not isinstance(plan, str):
            plan = None
        paused = bool(file.get('disabled'))
        if paused and not needs_pause_catalog(file.get('email'), identity, plan):
            continue
        name = Path(str(file.get('name', ''))).name
        local = read_json(AUTH_DIR / name, {}) if name and not paused else {}
        prefix = str(local.get('prefix', '')).strip()
        entry = {'key': key, 'prefix': prefix, 'identity': identity, 'plan_type': plan, 'pause_only': paused,
                 'label': str(file.get('email') or '').strip() or 'Connected account'}
        if previous.get('identity') != identity or previous.get('plan_type') != plan:
            previous = {}
        try:
            meta = account_metadata(file)
            auth = meta.get('https://api.openai.com/auth') or {}
            account_id = (meta.get('chatgpt_account_id') or auth.get('chatgpt_account_id')
                          or file.get('chatgpt_account_id'))
            headers = {'Authorization': 'Bearer $TOKEN$', 'Accept': 'application/json',
                       'Originator': 'codex_cli_rs', 'Connection': 'close',
                       'User-Agent': f'codex_cli_rs/{version} (Linux; x86_64)'}
            if account_id:
                headers['Chatgpt-Account-Id'] = account_id
            if previous.get('etag'):
                headers['If-None-Match'] = previous['etag']
            response = management('/api-call', {
                'auth_index': file['auth_index'], 'method': 'GET',
                'url': 'https://chatgpt.com/backend-api/codex/models?client_version=' + version,
                'header': headers})
            status = response.get('status_code')
            if status == 304 and previous.get('models'):
                models = previous['models']
            elif status == 200:
                body = response.get('body') or {}
                if isinstance(body, str):
                    body = json.loads(body)
                models = body.get('models')
                if (not isinstance(models, list) or not models
                        or any(not isinstance(model, dict) or not isinstance(model.get('slug'), str)
                               for model in models)):
                    raise WatchError('Invalid account catalog')
            else:
                raise WatchError('Account access check failed')
            response_headers = response.get('header', {})
            etag = next((value for key, value in response_headers.items()
                         if key.lower() == 'etag'), previous.get('etag') if status == 304 else None)
            if isinstance(etag, list):
                etag = etag[0] if etag else None
            entry.update(models=models, etag=etag, checked_at=time.time(), failures=0,
                         status='current')
        except Exception as error:
            # The gateway answers 502, or not in time, when it could not reach OpenAI. That says
            # nothing about the account, so a network outage neither counts nor notifies.
            unreachable = isinstance(error, TimeoutError) or (isinstance(error, HTTPError) and error.code == 502)
            failures = previous.get('failures', 0) + (not unreachable)
            entry.update(models=previous.get('models', []),
                         checked_at=previous.get('checked_at'), etag=previous.get('etag'),
                         failures=failures, status='stale')
            if not paused and failures >= 3 and not previous.get('failure_notified'):
                entry['failure_notified'] = notify(
                    'Codex model access check failed',
                    f"Could not check {entry['label']} after repeated attempts. "
                    'The working catalog has been retained; check the router account status.')
            else:
                entry['failure_notified'] = previous.get('failure_notified', False)
        accounts.append(entry)
    return accounts


def visible_models(accounts):
    return {model['slug']: model for account in accounts for model in account.get('models', [])
            if model.get('visibility') == 'list'}


def dashboard_access(accounts):
    """Only advertised slugs and capabilities. Never share the private model cache."""
    result = {}
    for account in accounts:
        items = []
        visible = visible_models([account])
        for slug, model in sorted(visible.items()):
            if not re.fullmatch(r'[a-zA-Z0-9._/-]{1,120}', slug):
                continue
            levels = model.get('supported_reasoning_levels')
            persistent = isinstance(levels, list) and any(
                isinstance(level, dict) and level.get('effort') == 'persistent' for level in levels)
            items.append(dict(id=slug, persistent=persistent))
        if not account.get('identity'):
            continue
        result[account['identity']] = dict(
            checked_at=account.get('checked_at'), items=items[:200], plan_type=account.get('plan_type'),
            current=account.get('status') == 'current' and len(visible) == len(items) <= 200)
    return result


def router_models(version):
    config = tomllib.loads(CONFIG.read_text())
    provider = config['model_providers'][config['model_provider']]
    headers = gateway_headers(provider)
    payload = request_json(provider['base_url'].rstrip('/') + '/models?client_version=' + version,
                           headers, timeout=15)
    return payload.get('models', [])


async def daemon_snapshot():
    if not SOCKET.exists():
        return {'running': False, 'idle': False, 'models': set()}
    # Only the desktop daemon needs websockets; plain installs never import it.
    from websockets.asyncio.client import unix_connect
    async with unix_connect(str(SOCKET), uri='ws://localhost/', open_timeout=5,
                            max_size=MAX_BYTES) as connection:
        request_id = 0

        async def rpc(method, params):
            nonlocal request_id
            request_id += 1
            ident = request_id
            await connection.send(json.dumps({'id': ident, 'method': method, 'params': params}))
            while True:
                response = json.loads(await asyncio.wait_for(connection.recv(), 10))
                if response.get('id') == ident:
                    if 'error' in response:
                        raise WatchError('Codex daemon query failed')
                    return response['result']

        await rpc('initialize', {'clientInfo': {'name': 'model_access_watcher', 'version': '1.0'},
                                 'capabilities': {'experimentalApi': True}})
        await connection.send(json.dumps({'method': 'initialized', 'params': {}}))
        ids = []
        cursor = None
        while True:
            result = await rpc('thread/loaded/list', {'limit': 100, 'cursor': cursor})
            ids.extend(result.get('data', []))
            cursor = result.get('nextCursor')
            if not cursor:
                break
        idle = True
        for ident in ids:
            result = await rpc('thread/read', {'threadId': ident, 'includeTurns': False})
            if result.get('thread', {}).get('status', {}).get('type') != 'idle':
                idle = False
                break
        models = await rpc('model/list', {'includeHidden': False, 'limit': 100})
        return {'running': True, 'idle': idle,
                'models': {model['id'] for model in models.get('data', [])}}


def router_has_connections():
    pid = subprocess.check_output(
        ['/usr/bin/systemctl', 'show', 'cliproxyapi.service', '-p', 'MainPID', '--value'],
        text=True, timeout=5).strip()
    if not pid.isdigit() or pid == '0':
        return True
    inodes = set()
    for file in (Path('/proc') / pid / 'fd').iterdir():
        try:
            target = os.readlink(file)
            if target.startswith('socket:['):
                inodes.add(target[8:-1])
        except OSError:
            continue
    for family in ['tcp', 'tcp6']:
        for line in (Path('/proc') / pid / 'net' / family).read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) > 9 and fields[3] == '01' and fields[9] in inodes:
                return True
    return False


def safely_idle(require_router_idle=True):
    # Fail closed if task state or router activity cannot be established.
    try:
        for attempt in range(2):
            snapshot = asyncio.run(daemon_snapshot())
            if (not snapshot['running'] or not snapshot['idle']
                    or (require_router_idle and router_has_connections())):
                return False
            if attempt == 0:
                time.sleep(1)
        return True
    except Exception:
        return False


def version_key(version):
    return tuple(int(part) for part in re.findall(r'\d+', str(version)))


def access_client_version(installed, cache):
    """Check access as the newest stable Codex, so a lagging install still sees gated models."""
    if time.time() - cache.get('checked_at', 0) >= 3600:
        try:
            latest = request_json('https://registry.npmjs.org/@openai/codex/latest',
                                  {'User-Agent': 'Personal-Codex-model-access-watcher'}, timeout=10).get('version')
        except Exception:
            latest = None
        stable = isinstance(latest, str) and re.fullmatch(r'\d+\.\d+\.\d+', latest)
        # Keep the last good version through registry outages or odd tags.
        cache = {'version': latest if stable else cache.get('version'), 'checked_at': time.time()}
    known = [version for version in (installed, cache.get('version')) if version]
    if not known:
        raise WatchError('No Codex client version known yet')
    return max(known, key=version_key), cache


def split_slug(slug):
    """gpt-6.3-astra -> ('gpt-', '6.3', '-astra'); None when there is no version number."""
    match = re.fullmatch(r'(\D*?)(\d+(?:\.\d+)*)(.*)', slug)
    return match.groups() if match else None


def template_for(entries, slug):
    """Newest same-family sibling (gpt-6.2-astra for gpt-6.3-astra), else the channel's top model."""
    parts = split_slug(slug)
    family = [(split_slug(entry.get('id', '')), entry) for entry in entries]
    family = [(found[1], entry) for found, entry in family
              if parts and found and (found[0], found[2]) == (parts[0], parts[2])]
    return max(family, key=lambda item: version_key(item[0]))[1] if family else entries[0]


def synthesized_entry(template, slug, meta):
    entry = copy.deepcopy(template)
    parts = split_slug(slug)
    entry.update(id=slug, display_name=meta.get('display_name') or slug,
                 version=parts[0] + parts[1] if parts else slug)
    if meta.get('description'):
        entry['description'] = meta['description']
    if meta.get('context_window'):
        entry['context_length'] = meta['context_window']
    levels = [level['effort'] for level in meta.get('supported_reasoning_levels') or []
              if isinstance(level, dict) and level.get('effort')]
    if levels:
        entry['thinking'] = dict(entry.get('thinking') or {}, levels=levels)
    if meta.get('input_modalities'):
        entry['supportedInputModalities'] = list(meta['input_modalities'])
    return entry


def fetch_claude_models(previous):
    """Anthropic's model list through an enabled Claude account; the last good list on failure."""
    try:
        files = [file for file in management('/auth-files').get('files') or [] if isinstance(file, dict)]
    except Exception:
        files = []
    for file in files:
        if file.get('type') != 'claude' or file.get('disabled'):
            continue
        try:
            response = management('/api-call', {
                'auth_index': file['auth_index'], 'method': 'GET', 'url': CLAUDE_MODELS,
                'header': {'Authorization': 'Bearer $TOKEN$', 'Accept': 'application/json', 'Connection': 'close',
                           'anthropic-version': '2023-06-01', 'anthropic-beta': 'oauth-2025-04-20'}})
            body = response.get('body') or {}
            if isinstance(body, str):
                body = json.loads(body)
            listed = body.get('data')
            if (response.get('status_code') == 200 and isinstance(listed, list) and listed
                    and all(isinstance(model, dict) and isinstance(model.get('id'), str) for model in listed)):
                return listed
        except Exception:
            continue
    return previous or []


def supported(capabilities, *path):
    node = capabilities
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return isinstance(node, dict) and node.get('supported') is True


def claude_line(model_id):
    """claude-opus-5-6 -> 'opus'; None for older names such as claude-3-7-sonnet-20250219."""
    match = re.fullmatch(r'claude-([a-z]+)(?:-\d+)+', model_id)
    return match.group(1) if match else None


def claude_entry(template, model):
    """The newest same-line sibling's entry with Anthropic's own name, limits and thinking modes."""
    entry = copy.deepcopy(template)
    entry.update(id=model['id'], display_name=model.get('display_name') or model['id'])
    try:
        entry['created'] = int(datetime.fromisoformat(model['created_at'].replace('Z', '+00:00')).timestamp())
    except (KeyError, AttributeError, TypeError, ValueError):
        pass
    for key, field in (('context_length', 'max_input_tokens'), ('max_completion_tokens', 'max_tokens')):
        value = model.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            entry[key] = value
    capabilities = model.get('capabilities')
    if not isinstance(capabilities, dict):
        return entry
    thinking = dict(entry.get('thinking') or {})
    effort = capabilities.get('effort')
    levels = [level for level in effort if level != 'supported' and supported(effort, level)] \
        if isinstance(effort, dict) else []
    if levels:
        thinking['levels'] = levels
    if isinstance((capabilities.get('thinking') or {}).get('types'), dict):
        disabled = supported(capabilities, 'thinking', 'types', 'disabled')
        between = supported(capabilities, 'thinking', 'types', 'between_tools') and not disabled
        thinking.update(zero_allowed=disabled or between,
                        dynamic_allowed=supported(capabilities, 'thinking', 'types', 'adaptive'))
        if between:
            thinking['disable_type'] = 'between_tools'
        else:
            thinking.pop('disable_type', None)
    if thinking:
        entry['thinking'] = thinking
    if 'image_input' in capabilities:
        entry['supportedInputModalities'] = ['text', 'image'] if supported(capabilities, 'image_input') else ['text']
    if 'server_tools' in capabilities:
        native = dict(entry.get('native_capabilities') or {})
        native.pop('web_search', None)
        if supported(capabilities, 'server_tools', 'web_search'):
            native['web_search'] = True
        entry.pop('native_capabilities', None)
        if native:
            entry['native_capabilities'] = native
    return entry


def overlay_claude(models, listed):
    """Add active Anthropic-listed Claude models the upstream catalog lacks; upstream entries always win."""
    entries = models.get('claude')
    if not isinstance(entries, list) or not entries:
        return []
    # Templates come from upstream entries only, never from a copy added in this loop.
    upstream_entries = [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get('id'), str)]
    known = {entry['id'] for entry in upstream_entries}
    added = []
    for model in listed:
        line = claude_line(model['id'])
        if not line or model['id'] in known or model.get('lifecycle', 'active') != 'active':
            continue
        siblings = [entry for entry in upstream_entries if claude_line(entry['id']) == line
                    and isinstance(entry.get('created'), (int, float))]
        if not siblings:
            continue
        template = max(siblings, key=lambda entry: entry['created'])
        entries.insert(entries.index(template), claude_entry(template, model))
        known.add(model['id'])
        added.append(model['id'])
    return added


def overlay_catalogs(models, client, account_models, claude_models=()):
    """Add account-visible Codex slugs and Anthropic-listed Claude models each upstream catalog lacks;
    upstream entries always win."""
    models, client = copy.deepcopy(models), copy.deepcopy(client)
    upstream_ids = {entry.get('id') for channel in CODEX_CHANNELS for entry in models.get(channel) or []}
    client_slugs = {entry.get('slug') for entry in client['models']}
    added = set()
    for slug, meta in sorted(account_models.items()):
        if slug not in upstream_ids:
            plans = {PLAN_CHANNELS[plan] for plan in meta.get('available_in_plans') or []
                     if plan in PLAN_CHANNELS}
            for channel in CODEX_CHANNELS:
                entries = models.get(channel)
                if entries and (not plans or channel in plans):
                    template = template_for(entries, slug)
                    entries.insert(entries.index(template), synthesized_entry(template, slug, meta))
                    added.add(slug)
        if slug not in client_slugs:
            client['models'].append(copy.deepcopy(meta))
            added.add(slug)
    added.update(overlay_claude(models, claude_models))
    return models, client, sorted(added)


def valid_upstream(name, data):
    if not isinstance(data, dict):
        return False
    if name == 'models.json':
        # The gateway refuses the whole catalog when any channel lists a model twice.
        for entries in data.values():
            ids = [entry['id'].strip() for entry in (entries if isinstance(entries, list) else ())
                   if isinstance(entry, dict) and isinstance(entry.get('id'), str)]
            if len(ids) != len(set(ids)):
                return False
        lists = [data.get(channel) for channel in CODEX_CHANNELS if channel in data]
        return (any(lists) and all(isinstance(entries, list) and all(isinstance(entry, dict) for entry in entries)
                                   for entries in lists))
    entries = data.get('models')
    return (isinstance(entries, list) and bool(entries)
            and all(isinstance(entry, dict) and isinstance(entry.get('slug'), str) for entry in entries))


def fetch_upstream(name, etags):
    """Fetch an upstream catalog (primary, then fallback); keep the last good copy on failure."""
    cached = STATE / ('upstream-' + name)
    for url in UPSTREAM[name]:
        headers = {'User-Agent': 'Personal-Codex-model-access-watcher', 'Connection': 'close'}
        if etags.get(url) and cached.exists():
            headers['If-None-Match'] = etags[url]
        try:
            with urlopen(Request(url, headers=headers), timeout=20) as response:
                raw = response.read(MAX_BYTES + 1)
                etag = response.headers.get('ETag')
            data = json.loads(raw) if len(raw) <= MAX_BYTES else None
        except HTTPError as error:
            if error.code == 304 and cached.exists():
                return json.loads(cached.read_text()), {url: etags[url]}
            continue
        except (OSError, ValueError):
            continue
        if valid_upstream(name, data):
            atomic_json(cached, data)
            return data, {url: etag} if etag else {}
    if cached.exists():
        print(f'Upstream {name} unavailable or invalid; using the last good copy')
        return json.loads(cached.read_text()), {}
    raise WatchError('Upstream model catalog unavailable')


def refresh_router_catalogs():
    """Ask the gateway to reread both overlay files and confirm it accepted them."""
    try:
        result = management('/routing/model-definitions/refresh', {}, prefix='/v8/management', timeout=90)
    except HTTPError as error:
        # 502 still carries per-catalog statuses; an unrelated devin-catalog failure is not ours.
        result = json.loads(error.read(MAX_BYTES))
    failed, refused = [], []
    for name, path in (('catalog', CATALOG / 'models.json'),
                       ('codex-catalog', CATALOG / 'codex_client_models.json')):
        status = (result.get('catalogs') or {}).get(name) or {}
        if status.get('source') != str(path) or status.get('error') or not status.get('refreshed'):
            failed.append(name)
            if (status.get('source') or str(path)) == str(path):  # An error may answer without any catalog.
                refused.append(path.name)
    if failed:
        error = WatchError(f'Gateway did not accept the {failed[0]} overlay')
        error.refused = refused  # It applies each catalog on its own, and one it reads elsewhere was not judged.
        raise error


def refresh_overlay(available, previous):
    """Write upstream + account overlay catalogs for the gateway; refresh it when they change."""
    etags = previous.get('upstream_etags') or {}
    models, models_etag = fetch_upstream('models.json', etags)
    client, client_etag = fetch_upstream('codex_client_models.json', etags)
    claude = fetch_claude_models(previous.get('claude_models'))
    models, client, added = overlay_catalogs(models, client, available, claude)
    digest = hashlib.sha256()
    wanted = {'models.json': models, 'codex_client_models.json': client}
    accepted = {name: (CATALOG / name).read_text() for name in wanted if (CATALOG / name).exists()}
    try:
        for name, data in wanted.items():
            atomic_json(CATALOG / name, data)
            digest.update((CATALOG / name).read_bytes())
        refreshed = previous.get('overlay_hash') != digest.hexdigest()
        if refreshed:
            refresh_router_catalogs()
    except Exception as error:
        # The gateway keeps the last catalog it accepted in memory; a restart must find that one on disk.
        for name in getattr(error, 'refused', accepted):
            if name in accepted:
                atomic_json(CATALOG / name, json.loads(accepted[name]))
        raise
    return {'upstream_etags': {**models_etag, **client_etag}, 'overlay_hash': digest.hexdigest(),
            'catalog_overlay': added, 'claude_models': claude}, refreshed


def gateway_client():
    """The desktop's shared Codex client, when it exists and routes through this gateway."""
    if not CONFIG.exists():
        return False
    return tomllib.loads(CONFIG.read_text()).get('model_provider') == 'personal_codex_gateway'


def update():
    client = gateway_client()
    # Read the standalone Codex version as data; root never runs the user's binary.
    installed = json.loads(CODEX_PACKAGE.read_text())['version'] if CODEX_PACKAGE.exists() else None
    previous = read_json(STATE / 'state.json', {})
    version, latest_codex = access_client_version(installed, previous.get('latest_codex') or {})
    accounts = fetch_accounts(previous.get('accounts', {}), version)
    try:
        atomic_json(CATALOG / 'dashboard-access.json', dashboard_access(accounts))
    except OSError:
        print('Dashboard model list could not be updated')
    # Pause-only lookups must never register models, notify or reload clients.
    accounts = [a for a in accounts if not a.get('pause_only')]
    available = visible_models(accounts)
    if not available:
        raise WatchError('No confirmed account models; preserving the catalog')
    public_accounts = [{key: account.get(key) for key in
                        ['prefix', 'label', 'models', 'checked_at', 'status']} for account in accounts]
    atomic_json(STATE / 'access.json', {'checked_at': time.time(), 'accounts': public_accounts})
    known = set(previous.get('known_models', available))
    events = previous.get('new_models', {})
    for slug in set(available) - known:
        events[slug] = {'name': available[slug].get('display_name', slug), 'phase': 'detected'}
    known.update(available)
    try:
        overlay, refreshed = refresh_overlay(available, previous)
        overlay_error = None
    except Exception as error:
        # Without the ETag and the hash, the next run downloads upstream and asks the gateway again.
        overlay, refreshed = {key: previous.get(key) for key in ['catalog_overlay', 'claude_models']}, False
        overlay_error = error
    # Without the desktop's gateway client (a plain install), the overlay is the whole job.
    missing = set()
    # A refresh re-registers account models in the background; allow it a few seconds.
    for attempt in range(10 if refreshed else 1) if client else ():
        if attempt:
            time.sleep(1)
        registered = {model['slug'] for model in router_models(installed or version)
                      if '/' not in model.get('slug', '')}
        missing = set(available) - registered
        if not missing:
            break
    loaded_hash = previous.get('loaded_catalog_hash')
    catalog_hash = snapshot = None
    if client and USER_CATALOG_UNIT.exists():
        result = as_user(['/usr/bin/systemctl', '--user', 'start',
                          'codex-router-model-catalog.service'], timeout=70)
        if result.returncode:
            raise WatchError('User catalog validation or synchronization failed')
        content = USER_CATALOG.read_bytes()
        catalog_hash = hashlib.sha256(content).hexdigest()
        desired = {model['slug'] for model in json.loads(content)['models']
                   if model.get('visibility') == 'list'}
        snapshot = asyncio.run(daemon_snapshot())
    if snapshot and snapshot['running'] and (loaded_hash != catalog_hash or snapshot['models'] != desired):
        # Restarting this daemon cannot affect another client's router request.
        # Its own idle WebSocket sessions must not block a model-list refresh.
        if safely_idle(require_router_idle=False):
            result = as_user(['/usr/bin/systemctl', '--user', 'reload',
                              'codex-shared-server-start.service'], timeout=90)
            if result.returncode:
                raise WatchError('Codex background service reload failed')
            snapshot = asyncio.run(daemon_snapshot())
            if snapshot['models'] != desired:
                raise WatchError('Reloaded Codex catalog verification failed')
            loaded_hash = catalog_hash
    ready_names = []
    ready_slugs = []
    for slug, event in events.items():
        if slug not in available:
            continue
        if slug in missing:
            if event.get('phase') != 'waiting_for_router':
                if notify('New Codex model access detected',
                          event['name'] + ' is available to your account. '
                          'Router support is still pending; the watcher will keep checking.'):
                    event['phase'] = 'waiting_for_router'
        elif (not snapshot and not overlay_error) or (snapshot and loaded_hash == catalog_hash and any(
                model == slug or model.endswith('/' + slug) for model in snapshot['models'])):
            if event.get('phase') != 'ready':
                ready_names.append(event['name'])
                ready_slugs.append(slug)
        else:
            event['phase'] = 'waiting_for_idle'
    if ready_names and notify('New Codex models ready',
                              ', '.join(ready_names) + '. Background services have refreshed. '
                              'Reopen Codex if the model picker has not updated.'):
        for slug in ready_slugs:
            events[slug]['phase'] = 'ready'
    state = {'checked_at': time.time(), 'client_version': installed, 'access_client_version': version,
             'latest_codex': latest_codex, 'known_models': sorted(known), 'new_models': events,
             'accounts': {account['key']: account for account in accounts},
             'loaded_catalog_hash': loaded_hash, 'router_pending': sorted(missing),
             'reload_pending': bool(snapshot) and loaded_hash != catalog_hash, **overlay}
    atomic_json(STATE / 'state.json', state, mode=0o600)
    atomic_json(STATE / 'status.json', {
        key: state[key] for key in ['checked_at', 'client_version', 'access_client_version', 'known_models',
                                  'router_pending', 'reload_pending', 'catalog_overlay']})
    if overlay_error:
        raise overlay_error
    print(f'Checked {len(accounts)} accounts; {len(available)} visible models; '
          f"overlay: {', '.join(overlay['catalog_overlay']) or 'none'}; reload pending: {state['reload_pending']}")


def main():
    configure(site_config.desktop())
    os.umask(0o027)
    STATE.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (STATE / 'watch.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            update()
            atomic_json(STATE / 'health.json', {'checked_at': time.time(), 'failures': 0})
        except Exception:
            health = read_json(STATE / 'health.json', {})
            failures = health.get('failures', 0) + 1
            notified = health.get('notified', False)
            if failures >= 3 and not notified:
                notified = notify('Codex model refresh needs attention',
                                  'Automatic model access checks or catalog validation failed repeatedly. '
                                  'Your working catalog has been retained; an app or router update may be needed.')
            atomic_json(STATE / 'health.json', {'checked_at': time.time(), 'failures': failures,
                                              'notified': notified})
            raise


def failure_line(error):
    """The journal line for a failed run. Other errors show only their type: their text may quote response data."""
    reason = f': {error}' if isinstance(error, WatchError) else ''
    return f'Model access refresh failed ({type(error).__name__}{reason}); preserving working state'


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(failure_line(error))
        raise SystemExit(1)
