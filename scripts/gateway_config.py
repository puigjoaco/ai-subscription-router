"""The small subset of legacy/native v8 configuration used by repo scripts."""
import copy
import json
import os
from pathlib import Path
import re
import subprocess

import yaml

FALLBACK_BINARY = Path('/opt/cliproxyapi/8.0.7/cli-proxy-api')
RETRY = ('request-retry', 'max-retry-credentials', 'max-retry-interval')
COOLDOWN = ('disable-cooling', 'save-cooldown-status')
MANAGEMENT = ('allow-remote', 'secret-key', 'disable-control-panel', 'disable-auto-update-panel')
AFFINITY = ('strategy', 'session-affinity', 'session-affinity-ttl', 'session-affinity-subagents')
PATHS = {
    **{key: (('remote-management', key), ('management', key)) for key in MANAGEMENT},
    'usage-statistics-enabled': (('usage-statistics-enabled',),
        ('observability', 'usage', 'usage-statistics-enabled')),
    **{key: ((key,), ('routing', 'retry', key)) for key in RETRY},
    **{key: ((key,), ('routing', 'cooldown', key)) for key in COOLDOWN},
    'force-model-prefix': (('force-model-prefix',), ('routing', 'force-model-prefix')),
    **{key: (('routing', key), ('routing', key)) for key in AFFINITY},
}
MISSING = object()


def layout(config):
    if not isinstance(config, dict):
        raise ValueError('Expected a configuration mapping')
    version = config.get('config-version')
    if version is not None and (type(version) is not int or version != 8):
        raise ValueError('Unsupported config-version; inspect the configuration manually')
    nested = version == 8 or any(key in config for key in ('server', 'management', 'oauth', 'observability'))
    if nested:
        for legacy, native in PATHS.values():
            if legacy == native:
                continue
            if legacy[0] != 'quota-exceeded' and legacy[0] in config:
                raise ValueError('Mixed legacy/v8 configuration; inspect it manually')
            node = config
            for key in legacy:
                if not isinstance(node, dict) or key not in node:
                    break
                node = node[key]
            else:
                raise ValueError('Mixed legacy/v8 configuration; inspect it manually')
    return 'v8' if nested else 'legacy'


def setting_path(config, setting):
    return PATHS[setting][layout(config) == 'v8']


def get(config, setting, default=MISSING):
    node = config
    for key in setting_path(config, setting):
        if not isinstance(node, dict) or key not in node:
            if default is MISSING:
                raise ValueError('Missing configuration setting: ' + setting)
            return default
        node = node[key]
    return copy.deepcopy(node)


def _mapping_child(node, key):
    if not isinstance(node, yaml.MappingNode):
        raise ValueError('Expected a mapping while editing: ' + key)
    matches = [value for name, value in node.value if name.value == key]
    if len(matches) > 1:
        raise ValueError('Duplicate configuration key: ' + key)
    return matches[0] if matches else None


def validated_edit(original, updates, allow_add=()):
    """Edit scalar spans, retaining unrelated bytes/comments; validate the result.

    Existing keys are required, except explicitly permitted additions to an
    existing block mapping. Flow mappings and aliases are rejected if an edit
    cannot be proven to change only the requested settings.
    """
    text = original.decode()
    config = yaml.safe_load(text)
    expected = copy.deepcopy(config)
    tree = yaml.compose(text)
    edits = []
    for setting, value in updates.items():
        path = setting_path(config, setting)
        target, node = expected, tree
        for key in path[:-1]:
            if not isinstance(target.get(key), dict):
                raise ValueError('Missing configuration block: ' + key)
            target, node = target[key], _mapping_child(node, key)
        scalar = _mapping_child(node, path[-1])
        encoded = json.dumps(value, ensure_ascii=False)
        if scalar is None:
            if setting not in allow_add or node.flow_style or not node.value:
                raise ValueError('Missing configuration setting: ' + setting)
            # Insert before the first field, without changing surrounding comments.
            first = node.value[0][0].start_mark
            indent = first.column
            offset = first.index - indent
            edits.append((offset, offset, ' ' * indent + path[-1] + ': ' + encoded + '\n'))
        else:
            if not isinstance(scalar, yaml.ScalarNode) or scalar.style in ('|', '>'):
                raise ValueError('Expected a plain scalar setting: ' + setting)
            if scalar.start_mark.index == scalar.end_mark.index:
                # An implicit null is marked immediately after the colon.
                encoded = ' ' + encoded
            edits.append((scalar.start_mark.index, scalar.end_mark.index, encoded))
        target[path[-1]] = value
    for start, stop, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[stop:]
    try:
        actual = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError('Unexpected configuration change') from None
    if actual != expected:
        raise ValueError('Unexpected configuration change')
    return text.encode()


def disable_local_kv(original):
    """Set nested-v8 KV disabled, retaining other keys and comments verbatim."""
    text = original.decode()
    expected = yaml.safe_load(text)
    if layout(expected) != 'v8':
        raise ValueError('Local KV edit requires nested-v8 configuration')
    tree = yaml.compose(text)
    server = _mapping_child(tree, 'server')
    if not isinstance(server, yaml.MappingNode) or server.flow_style or not server.value:
        raise ValueError('Expected a nonempty server block mapping')
    kv = _mapping_child(server, 'kv-store')
    if kv is None:
        first = server.value[0][0].start_mark
        start = stop = first.index - first.column
        replacement = ' ' * first.column + 'kv-store: {disabled: true}\n'
        expected['server']['kv-store'] = {'disabled': True}
    else:
        disabled = _mapping_child(kv, 'disabled')
        if disabled is None:
            if kv.flow_style or not kv.value:
                raise ValueError('Expected a nonempty kv-store block mapping')
            first = kv.value[0][0].start_mark
            start = stop = first.index - first.column
            replacement = ' ' * first.column + 'disabled: true\n'
        else:
            if not isinstance(disabled, yaml.ScalarNode) or disabled.style in ('|', '>'):
                raise ValueError('Expected a scalar kv-store.disabled')
            start, stop = disabled.start_mark.index, disabled.end_mark.index
            replacement = ' true' if start == stop else 'true'
        expected['server']['kv-store']['disabled'] = True
    candidate = (text[:start] + replacement + text[stop:]).encode()
    try:
        actual = yaml.safe_load(candidate)
    except yaml.YAMLError:
        raise ValueError('Unexpected configuration change') from None
    if actual != expected:
        raise ValueError('Unexpected configuration change')
    return candidate


def remove_local_kv(original):
    """Remove only the cutover's KV safeguard before rolling back to 8.0.47."""
    text = original.decode()
    expected = yaml.safe_load(text)
    if layout(expected) != 'v8':
        raise ValueError('Local KV edit requires nested-v8 configuration')
    tree = yaml.compose(text)
    server = _mapping_child(tree, 'server')
    kv = _mapping_child(server, 'kv-store')
    if kv is None:
        return original
    if server.flow_style or expected['server']['kv-store'] != {'disabled': True}:
        raise ValueError('Unexpected KV settings; inspect privately before rollback')
    disabled = _mapping_child(kv, 'disabled')
    key = next(key for key, value in server.value if key.value == 'kv-store')
    # Remove only the field lines, retaining intervening/full-line comments.
    lines = text.splitlines(keepends=True)
    rows = {key.start_mark.line, disabled.start_mark.line}
    if (kv.flow_style and kv.end_mark.line != key.start_mark.line) or (
            disabled.end_mark.line != disabled.start_mark.line):
        raise ValueError('Unexpected multiline KV settings')
    candidate = ''.join(line for index, line in enumerate(lines) if index not in rows).encode()
    del expected['server']['kv-store']
    try:
        actual = yaml.safe_load(candidate)
    except yaml.YAMLError:
        raise ValueError('Unexpected configuration change') from None
    if actual != expected:
        raise ValueError('Unexpected configuration change')
    return candidate


SERVER_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def _server_block(text, expected):
    if layout(expected) != 'v8':
        raise ValueError('Server identity edit requires nested-v8 configuration')
    server = _mapping_child(yaml.compose(text), 'server')
    if not isinstance(server, yaml.MappingNode) or server.flow_style or not server.value:
        raise ValueError('Expected a nonempty server block mapping')
    return server


def set_server_id(original, server_id):
    """Pre-set 8.1's server.server-id so its startup rewrite is a no-op.

    8.1.x otherwise re-encodes the whole file once to add a random identity.
    The value must be the canonical lowercase UUID the gateway would keep.
    An existing different identity is never replaced.
    """
    if not SERVER_ID.fullmatch(server_id) or server_id.strip('0-') == '':
        raise ValueError('Expected a canonical nonzero lowercase UUID')
    text = original.decode()
    expected = yaml.safe_load(text)
    server = _server_block(text, expected)
    current = _mapping_child(server, 'server-id')
    if current is not None:
        if expected['server']['server-id'] == server_id:
            return original
        raise ValueError('A different server identity is already set; inspect privately')
    first = server.value[0][0].start_mark
    start = first.index - first.column
    candidate = (text[:start] + ' ' * first.column + f'server-id: "{server_id}"\n' + text[start:]).encode()
    expected['server']['server-id'] = server_id
    try:
        actual = yaml.safe_load(candidate)
    except yaml.YAMLError:
        raise ValueError('Unexpected configuration change') from None
    if actual != expected:
        raise ValueError('Unexpected configuration change')
    return candidate


def remove_server_id(original):
    """Remove only 8.1's server.server-id line before rolling back to 8.0.79."""
    text = original.decode()
    expected = yaml.safe_load(text)
    server = _server_block(text, expected)
    node = _mapping_child(server, 'server-id')
    if node is None:
        return original
    value = expected['server']['server-id']
    key = next(key for key, item in server.value if key.value == 'server-id')
    if (not isinstance(node, yaml.ScalarNode) or not isinstance(value, str)
            or not SERVER_ID.fullmatch(value) or node.end_mark.line != key.start_mark.line):
        raise ValueError('Unexpected server identity; inspect privately before rollback')
    lines = text.splitlines(keepends=True)
    candidate = ''.join(line for index, line in enumerate(lines) if index != key.start_mark.line).encode()
    del expected['server']['server-id']
    try:
        actual = yaml.safe_load(candidate)
    except yaml.YAMLError:
        raise ValueError('Unexpected configuration change') from None
    if actual != expected:
        raise ValueError('Unexpected configuration change')
    return candidate


def set_model_catalogs(original, sources):
    """Point models.<key> at each source, keeping other bytes; add the models block if absent."""
    text = original.decode()
    expected = yaml.safe_load(text)
    tree = yaml.compose(text)
    if not isinstance(tree, yaml.MappingNode) or tree.flow_style:
        raise ValueError('Expected a block configuration mapping')
    models = _mapping_child(tree, 'models')
    edits = []
    if models is None:
        block = 'models:\n' + ''.join(f'  {key}: {json.dumps(value)}\n' for key, value in sources.items())
        edits.append((len(text), len(text), ('' if text.endswith('\n') else '\n') + block))
        expected['models'] = dict(sources)
    else:
        if not isinstance(models, yaml.MappingNode) or models.flow_style or not models.value:
            raise ValueError('Expected a nonempty models block mapping')
        first = models.value[0][0].start_mark
        for key, value in sources.items():
            scalar = _mapping_child(models, key)
            if scalar is None:
                start = first.index - first.column
                edits.append((start, start, ' ' * first.column + f'{key}: {json.dumps(value)}\n'))
            elif not isinstance(scalar, yaml.ScalarNode) or scalar.style in ('|', '>'):
                raise ValueError('Expected a plain scalar setting: models.' + key)
            else:
                same = scalar.start_mark.index == scalar.end_mark.index
                edits.append((scalar.start_mark.index, scalar.end_mark.index, ' ' * same + json.dumps(value)))
            expected['models'][key] = value
    for start, stop, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[stop:]
    try:
        actual = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError('Unexpected configuration change') from None
    if actual != expected:
        raise ValueError('Unexpected configuration change')
    return text.encode()


def write_same_inode(path, candidate, original):
    """Keep the gateway's watched inode and refuse a changed preparation input."""
    with path.open('r+b') as stream:
        if stream.read() != original:
            raise ValueError('Config changed during preparation')
        stream.seek(0)
        stream.write(candidate)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def isolated_policy(config):
    """Normalize either schema into a legacy policy for v7/v8 test instances."""
    nested = layout(config) == 'v8'
    routing = copy.deepcopy(config.get('routing', {}))
    if not isinstance(routing, dict):
        raise ValueError('Expected a routing mapping')
    if nested:
        for key in ('retry', 'cooldown', 'force-model-prefix'):
            routing.pop(key, None)
    result = {'routing': routing} if 'routing' in config else {}
    absent = object()
    for setting in (*RETRY, *COOLDOWN, 'force-model-prefix'):
        value = get(config, setting, absent)
        if value is not absent:
            result[setting] = value
    quota = copy.deepcopy(config.get('quota-exceeded', {}))
    if not isinstance(quota, dict):
        raise ValueError('Expected a quota-exceeded mapping')
    if quota or 'quota-exceeded' in config:
        result['quota-exceeded'] = quota
    return result


def resolve_gateway_binary():
    """Read the effective systemd executable, with a known v8 fallback.

    This is a metadata query only; no unit is started, stopped, or changed.
    Call lazily so an explicit --binary (and --help) needs no systemd access.
    """
    try:
        result = subprocess.run(['systemctl', 'show', 'cliproxyapi', '--property=ExecStart', '--value'],
            capture_output=True, text=True, check=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return FALLBACK_BINARY
    matches = re.findall(r'(?:^|\{)\s*path=([^;]+?)\s*;', result.stdout)
    if len(matches) == 1:
        path = Path(matches[0])
        if path.is_absolute() and not re.search(r'\s', str(path)):
            return path
    return FALLBACK_BINARY
